use serde_json::json;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::io::{self, BufRead};
use std::time::{Duration, Instant};
use tokenizers::Tokenizer as Hf;
use toktier::{Device, ErrorCode, Policy, Runtime, Session, TokenPatch, Tokenizer};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;
const SHA: &str = "aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4";
const USAGE: &str = "token-append-pilot --check-parity PATH/TO/tokenizer.json [--stdin]";

fn check_ids(expected: &[u32], got: &[u32], step: usize, source: &str) -> Result<()> {
    if expected != got {
        let index = expected.iter().zip(got).take_while(|(a, b)| a == b).count();
        return Err(format!("{source} ID mismatch at step {step}, token {index}").into());
    }
    Ok(())
}

fn append(session: &mut Session, ids: &mut Vec<u32>, suffix: &str) -> Result<TokenPatch> {
    let patch = session.append(suffix)?;
    let keep = usize::try_from(patch.keep_tokens())?;
    if keep > ids.len() {
        return Err("patch keeps more IDs than available".into());
    }
    // A token may straddle the join. Replace the old tail, even for pure appends.
    ids.truncate(keep);
    ids.extend_from_slice(patch.replacement_ids());
    if ids.len() as u64 != patch.token_count() {
        return Err("invalid patched length".into());
    }
    Ok(patch)
}

fn controls(tok: &Tokenizer, hf: &Hf) -> Result<()> {
    let mut a = tok.open_session("a")?;
    let mut b = tok.open_session("b")?;
    let mut left = a.seed("hel")?.ids().to_vec();
    let mut right = b.seed("друг")?.ids().to_vec();
    let mut naive = left.clone();
    naive.extend_from_slice(hf.encode("lo", false)?.get_ids());
    let hello = hf.encode("hello", false)?;
    if naive == hello.get_ids() {
        return Err("invalid boundary control".into());
    }
    std::thread::scope(|scope| -> Result<()> {
        let other = scope.spawn(|| append(&mut b, &mut right, " текст"));
        append(&mut a, &mut left, "lo")?;
        other.join().map_err(|_| "second session failed")??;
        Ok(())
    })?;
    check_ids(hello.get_ids(), &left, 1, "boundary")?;
    check_ids(
        hf.encode("друг текст", false)?.get_ids(),
        &right,
        1,
        "second session",
    )?;
    let rev = a.revision();
    for invalid in ["jello", "hell"] {
        if !matches!(a.encode_transcript(invalid), Err(e) if e.code() == ErrorCode::SessionStateMismatch)
            || a.revision() != rev
        {
            return Err("changed prefix was not rejected cleanly".into());
        }
        check_ids(&left, a.snapshot()?.ids(), 1, "rejected edit")?;
    }
    append(&mut a, &mut left, "!")?;
    check_ids(
        hf.encode("hello!", false)?.get_ids(),
        &left,
        2,
        "after rejection",
    )?;
    for text in ["jello!", "je"] {
        let replaced = a.overwrite(text)?;
        check_ids(
            hf.encode(text, false)?.get_ids(),
            replaced.ids(),
            3,
            "overwrite",
        )?;
    }
    check_ids(&right, b.snapshot()?.ids(), 3, "isolation")?;
    b.delete()?;
    a.delete()?;
    let mut fresh = tok.open_session("a")?;
    check_ids(
        hf.encode("new", false)?.get_ids(),
        fresh.seed("new")?.ids(),
        0,
        "restart",
    )?;
    fresh.delete()?;
    Ok(())
}

fn synthetic() -> impl Iterator<Item = Result<String>> {
    let seed: String = "def example(): return 'София 42'\n"
        .chars()
        .cycle()
        .take(40_960)
        .collect();
    let parts = [
        " hel",
        "lo",
        " e",
        "\u{301}",
        " 👩",
        "\u{200d}💻",
        " 中文\r",
        "\n",
        "<|im_",
        "start|>assistant\n",
        "Пример ",
        "é",
        " 🇧",
        "🇬",
        " 12345",
        "<|im_end|>\n",
    ];
    std::iter::once(Ok(seed)).chain(
        parts
            .into_iter()
            .cycle()
            .take(256)
            .map(|s| Ok(s.to_owned())),
    )
}

fn replay(
    tok: &Tokenizer,
    hf: &Hf,
    input: impl Iterator<Item = Result<String>>,
    mode: &str,
) -> Result<()> {
    let mut session = tok.open_session("pilot")?;
    let mut text = String::new();
    let mut ids = Vec::new();
    let mut paths = BTreeMap::<String, usize>::new();
    let mut reused = 0usize;
    let mut digest = Sha256::new();
    let mut steps = 0;
    let (mut delta_time, mut full_time, mut fast_time) =
        (Duration::ZERO, Duration::ZERO, Duration::ZERO);
    for chunk in input {
        let chunk = chunk?;
        text.push_str(&chunk);
        let start = Instant::now();
        if steps == 0 {
            ids = session.seed(&text)?.ids().to_vec();
            delta_time += start.elapsed();
        } else {
            let patch = append(&mut session, &mut ids, &chunk)?;
            delta_time += start.elapsed();
            reused += usize::from(patch.keep_tokens() > 0);
            *paths.entry(patch.execution().path.clone()).or_default() += 1;
        }
        let start = Instant::now();
        let full = tok.encode(&text)?.ids().to_vec();
        full_time += start.elapsed();
        let start = Instant::now();
        let fast = hf.encode_fast(text.as_str(), false)?.get_ids().to_vec();
        fast_time += start.elapsed();

        let reference = hf.encode(text.as_str(), false)?;
        let expected = reference.get_ids();
        check_ids(expected, &ids, steps, "patch")?;
        check_ids(expected, session.snapshot()?.ids(), steps, "snapshot")?;
        check_ids(expected, &full, steps, "TokTier full")?;
        check_ids(expected, &fast, steps, "HF fast")?;
        digest.update((ids.len() as u64).to_le_bytes());
        for id in &ids {
            digest.update(id.to_le_bytes());
        }
        steps += 1;
    }
    session.delete()?;
    if steps < 2 {
        return Err("expected a seed and at least one append".into());
    }
    if mode == "synthetic" && reused == 0 {
        return Err("long replay never reused a prefix".into());
    }
    println!(
        "{}",
        json!({
            "parity": true, "mode": mode, "tokenizer_sha256": SHA,
            "states": steps, "append_paths": paths, "appends_reusing_ids": reused,
            "final_tokens": ids.len(),
            "trace_sha256": hex(&digest.finalize()),
            "total_us": {"session": delta_time.as_micros(), "toktier_full": full_time.as_micros(),
                         "hf_fast": fast_time.as_micros()}
        })
    );
    Ok(())
}

fn hex(bytes: &[u8]) -> String {
    use std::fmt::Write;
    bytes.iter().fold(String::new(), |mut s, b| {
        write!(s, "{b:02x}").unwrap();
        s
    })
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args == ["--help"] {
        println!("{USAGE}");
        return Ok(());
    }
    let (path, stdin) = match args.as_slice() {
        [flag, file] if flag == "--check-parity" => (file, false),
        [flag, file, opt] if flag == "--check-parity" && opt == "--stdin" => (file, true),
        _ => return Err(USAGE.into()),
    };
    let bytes = std::fs::read(path)?;
    if hex(&Sha256::digest(&bytes)) != SHA {
        return Err("expected pinned Qwen3-8B tokenizer.json (SHA-256 mismatch)".into());
    }
    let hf = Hf::from_bytes(bytes)?;
    let tok = Runtime::builder()
        .device(Device::Cpu)
        .policy(Policy::Supported)
        .build()?
        .load_local("qwen3_8b", path)?;
    if stdin {
        let input = io::stdin()
            .lock()
            .lines()
            .map(|line| -> Result<String> { Ok(serde_json::from_str(&line?)?) });
        replay(&tok, &hf, input, "stdin")
    } else {
        controls(&tok, &hf)?;
        replay(&tok, &hf, synthetic(), "synthetic")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_same_length_wrong_ids() {
        assert!(check_ids(&[1, 2], &[1, 3], 8, "session").is_err());
    }

    #[test]
    fn rejects_truncated_and_extra_ids() {
        assert!(check_ids(&[1, 2], &[1], 0, "session").is_err());
        assert!(check_ids(&[1], &[1, 2], 0, "session").is_err());
    }
}
