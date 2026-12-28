use enc_v3::{
    encode::{Codec, Recipe, execute},
    governor::Governor,
};
use std::path::Path;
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
    let mut data = execute(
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
    )
    .await?;
    data["tick_ns"] = serde_json::json!(ticks);
    ticks.sort_unstable();
    data["p99_ns"] = ticks[989].into();
    println!("{data}");
    Ok(())
}
