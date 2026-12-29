use std::fs::File;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::path::Path;

pub const TARGET_SAMPLE_RATE: u32 = 16_000;

#[derive(Debug)]
pub struct WavError(pub String);

impl std::fmt::Display for WavError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

pub struct WavStreamReader {
    reader: BufReader<File>,
    data_offset: u64,
    data_bytes: u64,
    bytes_read: u64,
    scratch: Vec<u8>,
    pub sample_rate: u32,
    pub channels: u16,
    pub duration_sec: f64,
}

impl WavStreamReader {
    pub fn open(path: &Path) -> Result<Self, WavError> {
        let file = File::open(path).map_err(|e| WavError(format!("cannot open wav: {e}")))?;
        let file_len = file
            .metadata()
            .map_err(|e| WavError(format!("cannot stat wav: {e}")))?
            .len();
        let mut reader = BufReader::with_capacity(64 * 1024, file);

        let mut riff = [0u8; 12];
        reader
            .read_exact(&mut riff)
            .map_err(|_| WavError("truncated RIFF/WAVE header".into()))?;
        if &riff[0..4] != b"RIFF" || &riff[8..12] != b"WAVE" {
            return Err(WavError("expected RIFF/WAVE container".into()));
        }

        let mut fmt_seen = false;
        let mut sample_rate = 0u32;
        let mut channels = 0u16;
        let mut bits_per_sample = 0u16;
        let mut data_offset = 0u64;
        let mut data_bytes = 0u64;
        let mut data_seen = false;

        let mut pos: u64 = 12;
        while pos + 8 <= file_len {
            let mut hdr = [0u8; 8];
            if reader.read_exact(&mut hdr).is_err() {
                break;
            }
            let chunk_id = &hdr[0..4];
            let chunk_size = u32::from_le_bytes([hdr[4], hdr[5], hdr[6], hdr[7]]) as u64;
            let payload_start = pos + 8;
            let padded_size = chunk_size + (chunk_size & 1);

            if chunk_id == b"fmt " {
                if chunk_size < 16 {
                    return Err(WavError("invalid fmt chunk size".into()));
                }
                let mut fmt_buf = [0u8; 16];
                reader
                    .read_exact(&mut fmt_buf)
                    .map_err(|_| WavError("truncated fmt chunk".into()))?;
                let audio_format = u16::from_le_bytes([fmt_buf[0], fmt_buf[1]]);
                channels = u16::from_le_bytes([fmt_buf[2], fmt_buf[3]]);
                sample_rate = u32::from_le_bytes([fmt_buf[4], fmt_buf[5], fmt_buf[6], fmt_buf[7]]);
                bits_per_sample = u16::from_le_bytes([fmt_buf[14], fmt_buf[15]]);
                if audio_format != 1 || channels != 1 || sample_rate != TARGET_SAMPLE_RATE || bits_per_sample != 16 {
                    return Err(WavError(
                        "expected 16kHz mono 16-bit PCM WAV".into(),
                    ));
                }
                fmt_seen = true;
                let skip = padded_size.saturating_sub(16);
                if skip > 0 {
                    reader
                        .seek(SeekFrom::Current(skip as i64))
                        .map_err(|e| WavError(format!("seek failed: {e}")))?;
                }
            } else if chunk_id == b"data" {
                data_offset = payload_start;
                let avail = file_len.saturating_sub(payload_start);
                // Guard against bogus header sizes larger than file
                data_bytes = chunk_size.min(avail);
                data_bytes -= data_bytes & 1; // align to 2-byte PCM16 sample
                data_seen = true;
                break;
            } else {
                reader
                    .seek(SeekFrom::Current(padded_size as i64))
                    .map_err(|e| WavError(format!("seek failed: {e}")))?;
            }
            pos = payload_start + padded_size;
        }

        if !fmt_seen || !data_seen {
            return Err(WavError("missing fmt or data chunk in WAV".into()));
        }
        let duration_sec = (data_bytes as f64) / ((TARGET_SAMPLE_RATE as f64) * 2.0);
        let _ = bits_per_sample;
        Ok(Self {
            reader,
            data_offset,
            data_bytes,
            bytes_read: 0,
            scratch: Vec::new(),
            sample_rate,
            channels,
            duration_sec,
        })
    }

    pub fn rewind(&mut self) -> Result<(), WavError> {
        self.reader
            .seek(SeekFrom::Start(self.data_offset))
            .map_err(|e| WavError(format!("rewind failed: {e}")))?;
        self.bytes_read = 0;
        Ok(())
    }

    /// Reads up to `out.len()` PCM16 samples normalized into `[-1.0, 1.0]`.
    pub fn read_samples(&mut self, out: &mut [f32]) -> Result<usize, WavError> {
        let remaining_bytes = self.data_bytes.saturating_sub(self.bytes_read);
        if remaining_bytes < 2 || out.is_empty() {
            return Ok(0);
        }
        let want_bytes = ((out.len() as u64) * 2).min(remaining_bytes) as usize;
        if self.scratch.len() < want_bytes {
            self.scratch.resize(want_bytes, 0);
        }
        let buf = &mut self.scratch[..want_bytes];
        let mut filled = 0usize;
        while filled < want_bytes {
            let n = self
                .reader
                .read(&mut buf[filled..])
                .map_err(|e| WavError(format!("read failed: {e}")))?;
            if n == 0 {
                break;
            }
            filled += n;
        }
        filled -= filled & 1;
        self.bytes_read += filled as u64;
        let samples = filled / 2;
        for (i, chunk) in buf[..filled].chunks_exact(2).enumerate() {
            let s = i16::from_le_bytes([chunk[0], chunk[1]]);
            out[i] = (s as f32) / 32768.0;
        }
        Ok(samples)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn build_wav(sample_rate: u32, channels: u16, bits: u16, samples: &[i16], extra_chunk: bool) -> Vec<u8> {
        let mut body = Vec::new();
        body.extend_from_slice(b"WAVE");
        body.extend_from_slice(b"fmt ");
        body.extend_from_slice(&16u32.to_le_bytes());
        body.extend_from_slice(&1u16.to_le_bytes()); // PCM
        body.extend_from_slice(&channels.to_le_bytes());
        body.extend_from_slice(&sample_rate.to_le_bytes());
        let byte_rate = sample_rate * (channels as u32) * (bits as u32 / 8);
        let block_align = channels * (bits / 8);
        body.extend_from_slice(&byte_rate.to_le_bytes());
        body.extend_from_slice(&block_align.to_le_bytes());
        body.extend_from_slice(&bits.to_le_bytes());
        if extra_chunk {
            body.extend_from_slice(b"LIST");
            body.extend_from_slice(&5u32.to_le_bytes());
            body.extend_from_slice(b"hello\0"); // padded to 6 bytes
        }
        let data_bytes: Vec<u8> = samples.iter().flat_map(|s| s.to_le_bytes()).collect();
        body.extend_from_slice(b"data");
        body.extend_from_slice(&(data_bytes.len() as u32).to_le_bytes());
        body.extend_from_slice(&data_bytes);

        let mut out = Vec::new();
        out.extend_from_slice(b"RIFF");
        out.extend_from_slice(&(body.len() as u32).to_le_bytes());
        out.extend_from_slice(&body);
        out
    }

    fn write_temp(name: &str, bytes: &[u8]) -> std::path::PathBuf {
        let path = std::env::temp_dir().join(format!("lectra_test_{name}_{}.wav", std::process::id()));
        let mut f = File::create(&path).unwrap();
        f.write_all(bytes).unwrap();
        path
    }

    #[test]
    fn reads_valid_wav_with_extra_metadata_chunk_and_rewinds() {
        let raw = build_wav(16_000, 1, 16, &[0, 16384, -16384, 32767], true);
        let path = write_temp("ok", &raw);
        let mut r = WavStreamReader::open(&path).unwrap();
        let mut buf = [0f32; 2];
        assert_eq!(r.read_samples(&mut buf).unwrap(), 2);
        assert!((buf[1] - 0.5).abs() < 1e-3);
        assert_eq!(r.read_samples(&mut buf).unwrap(), 2);
        assert_eq!(r.read_samples(&mut buf).unwrap(), 0);
        r.rewind().unwrap();
        assert_eq!(r.read_samples(&mut buf).unwrap(), 2);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn rejects_wrong_sample_rate_and_stereo() {
        let bad_sr = write_temp("sr", &build_wav(44_100, 1, 16, &[0; 4], false));
        assert!(WavStreamReader::open(&bad_sr).is_err());
        let _ = std::fs::remove_file(bad_sr);

        let bad_ch = write_temp("ch", &build_wav(16_000, 2, 16, &[0; 8], false));
        assert!(WavStreamReader::open(&bad_ch).is_err());
        let _ = std::fs::remove_file(bad_ch);
    }
}
