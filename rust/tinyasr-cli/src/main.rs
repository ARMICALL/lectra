mod wav_stream;

use std::env;
use std::fs::{self, File};
use std::io::{self, BufWriter, Write};
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Instant;

use tinyasr::{DEFAULT_BEAM, Models, Transcription, Word, lid};
use wav_stream::{TARGET_SAMPLE_RATE, WavStreamReader};

const TINYASR_REV: &str = "c2e03f26442ab2e4b9e14c3919a85eede2f86d84";
const MAX_WORDS_PER_SEGMENT: usize = 35;
const PAUSE_SPLIT_SEC: f32 = 1.8;

struct Args {
    input: PathBuf,
    model_dir: PathBuf,
    asr_pack: String,
    lang: String,
    threads: usize,
    chunk_sec: usize,
    beam: usize,
    word_timestamps: bool,
    progress_jsonl: bool,
    output: Option<PathBuf>,
}

struct Segment {
    id: usize,
    paragraph_id: usize,
    start_sec: f32,
    end_sec: f32,
    lang: String,
    text: String,
    words: Vec<Word>,
}

const USAGE: &str = "\
tinyasr-cli - isolated streaming ASR sidecar for Lectra (wraps dkaraush/tinyasr)

USAGE:
    tinyasr-cli --input <WAV> --model-dir <DIR> [OPTIONS]

REQUIRED:
    --input <PATH>              Path to 16 kHz mono 16-bit PCM WAV file
    --model-dir <DIR>           Directory containing ASR pack, silero_vad.onnx,
                                and optional tinylid.bin / tinypar.tpar

OPTIONS:
    --asr-pack <FILE>           ASR model pack filename (default: en-fa.tzf)
    --lang <CODE|auto>          Language code or 'auto' for tinylid (default: auto)
    --threads <1-32>            Worker threads (default: 4)
    --chunk-sec <5-120>         Streaming chunk size in seconds (default: 30)
    --beam <1-16>               Beam width (default: library default)
    --word-timestamps <BOOL>    Include per-word timestamps (default: true)
    --progress-jsonl            Emit JSONL progress events on stderr
    --output <PATH>             Write final JSON result to file instead of stdout
    -h, --help                  Print this help message and exit

EXIT CODES:
    0   Success (strict JSON written to stdout or --output)
    2   Invalid arguments or invalid WAV format
    3   Missing or unloadable model file
    4   ASR initialization or output write failure
";

enum ParseOutcome {
    Run(Args),
    Help,
}

fn parse_args() -> Result<ParseOutcome, String> {
    let mut input = None;
    let mut model_dir = None;
    let mut asr_pack = String::from("en-fa.tzf");
    let mut lang = String::from("auto");
    let mut threads = 4usize;
    let mut chunk_sec = 30usize;
    let mut beam = DEFAULT_BEAM;
    let mut word_timestamps = true;
    let mut progress_jsonl = false;
    let mut output = None;

    let mut it = env::args().skip(1);
    while let Some(flag) = it.next() {
        match flag.as_str() {
            "-h" | "--help" => return Ok(ParseOutcome::Help),
            "--input" => input = Some(PathBuf::from(it.next().ok_or("missing --input value")?)),
            "--model-dir" => model_dir = Some(PathBuf::from(it.next().ok_or("missing --model-dir value")?)),
            "--asr-pack" => asr_pack = it.next().ok_or("missing --asr-pack value")?,
            "--lang" => lang = it.next().ok_or("missing --lang value")?,
            "--threads" => threads = it.next().ok_or("missing --threads value")?.parse().map_err(|_| "bad --threads")?,
            "--chunk-sec" => chunk_sec = it.next().ok_or("missing --chunk-sec value")?.parse().map_err(|_| "bad --chunk-sec")?,
            "--beam" => beam = it.next().ok_or("missing --beam value")?.parse().map_err(|_| "bad --beam")?,
            "--word-timestamps" => {
                let v = it.next().ok_or("missing --word-timestamps value")?;
                word_timestamps = matches!(v.to_ascii_lowercase().as_str(), "true" | "1" | "yes");
            }
            "--progress-jsonl" => progress_jsonl = true,
            "--output" => output = Some(PathBuf::from(it.next().ok_or("missing --output value")?)),
            other => return Err(format!("unknown flag: {other}")),
        }
    }

    Ok(ParseOutcome::Run(Args {
        input: input.ok_or("--input is required")?,
        model_dir: model_dir.ok_or("--model-dir is required")?,
        asr_pack,
        lang,
        threads: threads.clamp(1, 32),
        chunk_sec: chunk_sec.clamp(5, 120),
        beam: beam.clamp(1, 16),
        word_timestamps,
        progress_jsonl,
        output,
    }))
}

fn write_json_str(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                use std::fmt::Write;
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn emit_error(code: &str, message: &str, retryable: bool, output: Option<&PathBuf>) {
    let mut s = String::from("{\"schema_version\":\"1.0\",\"ok\":false,\"error\":{\"code\":");
    write_json_str(&mut s, code);
    s.push_str(",\"message\":");
    write_json_str(&mut s, message);
    s.push_str(",\"retryable\":");
    s.push_str(if retryable { "true" } else { "false" });
    s.push_str("}}\n");
    if let Some(p) = output {
        let _ = fs::write(p, s.as_bytes());
    } else {
        let _ = io::stdout().write_all(s.as_bytes());
        let _ = io::stdout().flush();
    }
}

fn emit_progress(enabled: bool, line: &str) {
    if enabled {
        let _ = io::stderr().write_all(line.as_bytes());
        let _ = io::stderr().write_all(b"\n");
        let _ = io::stderr().flush();
    }
}

fn peak_rss_mb() -> f64 {
    if let Ok(status) = fs::read_to_string("/proc/self/status") {
        for line in status.lines() {
            if let Some(rest) = line.strip_prefix("VmHWM:") {
                if let Some(kb) = rest.split_whitespace().next().and_then(|v| v.parse::<f64>().ok()) {
                    return kb / 1024.0;
                }
            }
        }
    }
    0.0
}

fn append_word_text(dst: &mut String, word: &Word) {
    let cleaned = word.text.trim_matches(|c| c == '\n' || c == '\r');
    if cleaned.is_empty() {
        return;
    }
    if !word.join && !dst.is_empty() {
        dst.push(' ');
    }
    dst.push_str(cleaned);
}

fn build_segments(pieces: Vec<Vec<Word>>, lang: &str) -> (String, Vec<Segment>, usize) {
    let mut segments: Vec<Segment> = Vec::new();
    let mut full_text = String::new();
    let mut para_id = 0usize;
    let mut total_words = 0usize;

    for piece in pieces {
        let mut cur_words: Vec<Word> = Vec::new();
        let mut cur_text = String::new();
        let mut prev_end: Option<f32> = None;

        let flush = |segs: &mut Vec<Segment>, full: &mut String, pid: usize, cw: &mut Vec<Word>, ct: &mut String| {
            if cw.is_empty() || ct.trim().is_empty() {
                cw.clear();
                ct.clear();
                return;
            }
            let start_sec = cw.first().map(|w| w.start).unwrap_or(0.0);
            let end_sec = cw.last().map(|w| w.end).unwrap_or(start_sec);
            if !full.is_empty() {
                full.push(' ');
            }
            full.push_str(ct.trim());
            segs.push(Segment {
                id: segs.len(),
                paragraph_id: pid,
                start_sec,
                end_sec,
                lang: lang.to_string(),
                text: ct.trim().to_string(),
                words: std::mem::take(cw),
            });
            ct.clear();
        };

        for w in piece {
            let has_break = w.text.contains('\n');
            if has_break && !cur_words.is_empty() {
                flush(&mut segments, &mut full_text, para_id, &mut cur_words, &mut cur_text);
                para_id += 1;
                full_text.push_str("\n\n");
            } else if let Some(pe) = prev_end {
                if (w.start - pe) >= PAUSE_SPLIT_SEC || cur_words.len() >= MAX_WORDS_PER_SEGMENT {
                    flush(&mut segments, &mut full_text, para_id, &mut cur_words, &mut cur_text);
                }
            }
            prev_end = Some(w.end);
            let trimmed = w.text.trim_matches(|c| c == '\n' || c == '\r');
            if !trimmed.is_empty() {
                total_words += 1;
                append_word_text(&mut cur_text, &w);
                cur_words.push(Word {
                    text: trimmed.to_string(),
                    start: w.start,
                    end: w.end,
                    join: w.join,
                });
            }
        }
        flush(&mut segments, &mut full_text, para_id, &mut cur_words, &mut cur_text);
    }

    (full_text, segments, total_words)
}

fn run(args: &Args) -> Result<(), (ExitCode, &'static str, String, bool)> {
    let start_clock = Instant::now();
    let asr_path = args.model_dir.join(&args.asr_pack);
    let vad_path = args.model_dir.join("silero_vad.onnx");
    let para_path = args.model_dir.join("tinypar.tpar");
    let lid_path = args.model_dir.join("tinylid.bin");

    if !asr_path.is_file() {
        return Err((ExitCode::from(3), "MODEL_MISSING", format!("missing ASR pack: {}", asr_path.display()), false));
    }
    if !vad_path.is_file() {
        return Err((ExitCode::from(3), "MODEL_MISSING", format!("missing VAD model: {}", vad_path.display()), false));
    }

    let mut wav = WavStreamReader::open(&args.input)
        .map_err(|e| (ExitCode::from(2), "INVALID_WAV_FORMAT", e.to_string(), false))?;

    let mut models = Models::load_file(&asr_path, &vad_path)
        .map_err(|e| (ExitCode::from(3), "MODEL_LOAD_FAILED", e.to_string(), false))?;
    let para_enabled = if para_path.is_file() {
        models
            .set_para_file(Some(&para_path))
            .map_err(|e| (ExitCode::from(3), "PARA_LOAD_FAILED", e.to_string(), false))?;
        true
    } else {
        false
    };
    models.set_threads(args.threads);

    let model_langs: Vec<String> = models.langs().into_iter().map(|s| s.to_string()).collect();
    let model_lang_refs: Vec<&str> = model_langs.iter().map(|s| s.as_str()).collect();

    // Language identification (tinylid) on up to 60 s of probe audio, then drop lid (~31 MB RAM freed).
    let mut detected_lang = model_langs.first().cloned().unwrap_or_else(|| "fa".to_string());
    let mut detected_conf = 1.0f32;
    let mut candidates: Vec<(String, f32)> = Vec::new();
    let mut lid_enabled = false;

    if lid_path.is_file() && (args.lang == "auto" || model_langs.len() > 1) {
        let lid_bytes = fs::read(&lid_path)
            .map_err(|e| (ExitCode::from(3), "LID_LOAD_FAILED", e.to_string(), false))?;
        let vad_bytes = fs::read(&vad_path)
            .map_err(|e| (ExitCode::from(3), "VAD_LOAD_FAILED", e.to_string(), false))?;
        let mut lid_model = lid::Model::from_bytes(&lid_bytes)
            .map_err(|e| (ExitCode::from(3), "LID_LOAD_FAILED", e.to_string(), false))?;
        let _ = lid_model.set_vad(&vad_bytes);
        lid_model.set_threads(args.threads);
        lid_enabled = true;

        let probe_len = (60 * TARGET_SAMPLE_RATE as usize).min((wav.duration_sec * TARGET_SAMPLE_RATE as f64) as usize + 16_000);
        let mut probe = vec![0f32; probe_len.max(1)];
        let got = wav
            .read_samples(&mut probe)
            .map_err(|e| (ExitCode::from(2), "INVALID_WAV_FORMAT", e.to_string(), false))?;
        probe.truncate(got);

        if got > 0 {
            let speech = lid_model.speech(&probe);
            let target = speech.as_deref().unwrap_or(&probe);
            if !target.is_empty() {
                let probs = lid_model.predict_parallel(target, lid::Mode::Fast);
                for (code, p) in lid_model.top(&probs, 3) {
                    candidates.push((code.to_string(), p));
                }
            }
            if let Some((best, p)) = lid_model.detect(&probe, &model_lang_refs) {
                detected_lang = best;
                detected_conf = p;
            }
        }
        wav.rewind()
            .map_err(|e| (ExitCode::from(2), "INVALID_WAV_FORMAT", e.to_string(), false))?;
        // lid_model, lid_bytes, vad_bytes, probe dropped here before ASR starts.
    }

    let chosen_lang = if args.lang == "auto" {
        detected_lang.clone()
    } else {
        args.lang.clone()
    };

    if args.progress_jsonl {
        let mut line = String::from("{\"type\":\"progress\",\"stage\":\"lid\",\"detected_lang\":");
        write_json_str(&mut line, &chosen_lang);
        line.push_str(&format!(",\"confidence\":{detected_conf:.4}}}"));
        emit_progress(true, &line);
    }

    let mut tr = Transcription::new(&models, &chosen_lang, args.beam)
        .map_err(|e| (ExitCode::from(4), "ASR_INIT_FAILED", e, false))?;

    let chunk_samples = args.chunk_sec * (TARGET_SAMPLE_RATE as usize);
    let mut buf = vec![0f32; chunk_samples];
    let mut total_samples_read: u64 = 0;
    let total_samples_est = (wav.duration_sec * TARGET_SAMPLE_RATE as f64).max(1.0);
    let mut pieces: Vec<Vec<Word>> = Vec::new();
    let mut words_so_far: usize = 0;

    loop {
        let n = wav
            .read_samples(&mut buf)
            .map_err(|e| (ExitCode::from(2), "INVALID_WAV_FORMAT", e.to_string(), false))?;
        if n == 0 {
            break;
        }
        total_samples_read += n as u64;
        tr.push(&buf[..n]);
        for piece in tr.by_ref() {
            words_so_far += piece.len();
            pieces.push(piece);
        }
        if args.progress_jsonl {
            let pct = ((total_samples_read as f64) / total_samples_est * 100.0).clamp(0.0, 99.0);
            let pos_sec = (total_samples_read as f64) / (TARGET_SAMPLE_RATE as f64);
            emit_progress(
                true,
                &format!(
                    "{{\"type\":\"progress\",\"stage\":\"asr\",\"pct\":{pct:.1},\"audio_pos_sec\":{pos_sec:.2},\"duration_sec\":{:.2},\"words_so_far\":{words_so_far}}}",
                    wav.duration_sec
                ),
            );
        }
    }
    tr.finish();
    for piece in tr {
        words_so_far += piece.len();
        pieces.push(piece);
    }

    let (text, segments, word_count) = build_segments(pieces, &chosen_lang);
    let processing_ms = start_clock.elapsed().as_millis() as u64;
    let rtf = if wav.duration_sec > 0.0 {
        (processing_ms as f64 / 1000.0) / wav.duration_sec
    } else {
        0.0
    };
    let speech_sec: f64 = segments
        .iter()
        .map(|s| (s.end_sec - s.start_sec).max(0.0) as f64)
        .sum();
    let peak_rss = peak_rss_mb();

    let mut out = String::with_capacity(text.len() + segments.len() * 128 + 512);
    out.push_str("{\"schema_version\":\"1.0\",\"ok\":true,\"engine\":{\"name\":\"tinyasr-cli\",\"tinyasr_rev\":");
    write_json_str(&mut out, TINYASR_REV);
    out.push_str(",\"asr_pack\":");
    write_json_str(&mut out, &args.asr_pack);
    out.push_str(",\"vad\":\"silero_vad.onnx\",\"para_enabled\":");
    out.push_str(if para_enabled { "true" } else { "false" });
    out.push_str(",\"lid_enabled\":");
    out.push_str(if lid_enabled { "true" } else { "false" });
    out.push_str(&format!(",\"threads\":{}}}", args.threads));

    out.push_str(&format!(
        ",\"audio\":{{\"sample_rate\":{},\"channels\":{},\"duration_sec\":{:.3},\"speech_sec\":{:.3}}}",
        wav.sample_rate, wav.channels, wav.duration_sec, speech_sec
    ));

    out.push_str(",\"language\":{\"detected\":");
    write_json_str(&mut out, &chosen_lang);
    out.push_str(&format!(",\"confidence\":{detected_conf:.4},\"candidates\":["));
    if candidates.is_empty() {
        out.push_str("{\"code\":");
        write_json_str(&mut out, &chosen_lang);
        out.push_str(&format!(",\"score\":{detected_conf:.4}}}"));
    } else {
        for (i, (c, p)) in candidates.iter().enumerate() {
            if i > 0 {
                out.push(',');
            }
            out.push_str("{\"code\":");
            write_json_str(&mut out, c);
            out.push_str(&format!(",\"score\":{p:.4}}}"));
        }
    }
    out.push_str("]}");

    out.push_str(&format!(
        ",\"stats\":{{\"processing_ms\":{processing_ms},\"rtf\":{rtf:.5},\"word_count\":{word_count},\"segment_count\":{},\"peak_rss_mb\":{peak_rss:.2}}}",
        segments.len()
    ));

    out.push_str(",\"text\":");
    write_json_str(&mut out, &text);
    out.push_str(",\"segments\":[");
    for (si, seg) in segments.iter().enumerate() {
        if si > 0 {
            out.push(',');
        }
        out.push_str(&format!(
            "{{\"id\":{},\"paragraph_id\":{},\"start_sec\":{:.3},\"end_sec\":{:.3},\"lang\":",
            seg.id, seg.paragraph_id, seg.start_sec, seg.end_sec
        ));
        write_json_str(&mut out, &seg.lang);
        out.push_str(",\"text\":");
        write_json_str(&mut out, &seg.text);
        out.push_str(",\"words\":[");
        if args.word_timestamps {
            for (wi, w) in seg.words.iter().enumerate() {
                if wi > 0 {
                    out.push(',');
                }
                out.push_str("{\"text\":");
                write_json_str(&mut out, &w.text);
                out.push_str(&format!(",\"start_sec\":{:.3},\"end_sec\":{:.3}}}", w.start, w.end));
            }
        }
        out.push_str("]}");
    }
    out.push_str("]}\n");

    if let Some(ref p) = args.output {
        let mut f = BufWriter::new(
            File::create(p).map_err(|e| (ExitCode::from(4), "OUTPUT_WRITE_FAILED", e.to_string(), false))?,
        );
        f.write_all(out.as_bytes())
            .map_err(|e| (ExitCode::from(4), "OUTPUT_WRITE_FAILED", e.to_string(), false))?;
        f.flush()
            .map_err(|e| (ExitCode::from(4), "OUTPUT_WRITE_FAILED", e.to_string(), false))?;
    } else {
        io::stdout()
            .write_all(out.as_bytes())
            .map_err(|e| (ExitCode::from(4), "STDOUT_WRITE_FAILED", e.to_string(), false))?;
        let _ = io::stdout().flush();
    }

    Ok(())
}

fn main() -> ExitCode {
    let args = match parse_args() {
        Ok(ParseOutcome::Help) => {
            let _ = io::stdout().write_all(USAGE.as_bytes());
            let _ = io::stdout().flush();
            return ExitCode::SUCCESS;
        }
        Ok(ParseOutcome::Run(a)) => a,
        Err(msg) => {
            emit_error("INVALID_ARGS", &msg, false, None);
            return ExitCode::from(2);
        }
    };
    match run(&args) {
        Ok(()) => ExitCode::SUCCESS,
        Err((code, err_code, msg, retryable)) => {
            emit_error(err_code, &msg, retryable, args.output.as_ref());
            code
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_escapes_control_chars_quotes_and_backslashes() {
        let mut s = String::new();
        write_json_str(&mut s, "سلام \"تست\" \\\n\t\u{0001}");
        assert_eq!(s, "\"سلام \\\"تست\\\" \\\\\\n\\t\\u0001\"");
    }

    #[test]
    fn build_segments_splits_paragraphs_and_pauses() {
        let words = vec![
            Word { text: "سلام".into(), start: 0.0, end: 0.5, join: false },
            Word { text: "دنیا".into(), start: 0.6, end: 1.0, join: false },
            Word { text: "\nبعدی".into(), start: 1.2, end: 1.8, join: false },
            Word { text: "مبحث".into(), start: 4.5, end: 5.0, join: false },
        ];
        let (full, segs, count) = build_segments(vec![words], "fa");
        assert_eq!(count, 4);
        assert_eq!(segs.len(), 3);
        assert_eq!(segs[0].paragraph_id, 0);
        assert_eq!(segs[1].paragraph_id, 1);
        assert!(full.contains("\n\n"));
    }
}
