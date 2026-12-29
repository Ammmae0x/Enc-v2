use enc_v3::{
    encode::{Codec, Recipe, execute_studio},
    governor::Governor,
};
use std::{io::Read, path::Path};
fn cpu() -> i64 {
    let mut t = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: writable timespec on the current thread.
    assert_eq!(
        unsafe { libc::clock_gettime(libc::CLOCK_THREAD_CPUTIME_ID, &mut t) },
        0
    );
    t.tv_sec * 1000000000 + t.tv_nsec
}
#[tokio::main(flavor = "current_thread")]
async fn main() -> anyhow::Result<()> {
    let mut g = Governor::default();
    let mut ticks = vec![];
    for _ in 0..1000 {
        let t = cpu();
        g.tick(Path::new("/sys/fs/cgroup"))?;
        ticks.push(cpu() - t);
    }
    let studio = std::env::args_os()
        .nth(2)
        .map(|path| {
            let mut input = Vec::new();
            std::fs::File::open(path)?
                .take(16385)
                .read_to_end(&mut input)?;
            anyhow::ensure!(input.len() <= 16384, "studio options limit");
            Ok::<_, anyhow::Error>(serde_json::from_slice(&input)?)
        })
        .transpose()?;
    let mut data = execute_studio(
        Path::new("."),
        Recipe {
            codec: match std::env::args().nth(1).as_deref() {
                Some("avc") => Codec::Avc,
                Some("hevc") => Codec::Hevc,
                Some("av1") => Codec::Av1,
                _ => anyhow::bail!("codec"),
            },
            crf: 28,
            height: 240,
            crop: Some([608, 352, 16, 4]),
            logo: true,
            subtitles: true,
            gallery: true,
            trim: Some((1, 5)),
        },
        studio.as_ref(),
    )
    .await?;
    data["tick_ns"] = serde_json::json!(ticks);
    ticks.sort_unstable();
    data["p99_ns"] = ticks[989].into();
    println!("{data}");
    Ok(())
}
