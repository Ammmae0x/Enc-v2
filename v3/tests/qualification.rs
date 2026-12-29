use enc_v3::{
    ingress::{mirror, parse, segments},
    process::Group,
};
use std::{path::Path, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    process::Command,
    time::timeout,
};
#[tokio::test]
async fn child_and_grandchild_refuse_termination() -> anyhow::Result<()> {
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("../milestone7/reap_fixture.py");
    let mut child = Group::spawn(
        Command::new("/usr/bin/python3").arg("-I").arg(fixture),
        Duration::from_secs(5),
    )?;
    let pid = child.pid;
    let mut out = BufReader::new(child.stdout.take().unwrap()).lines();
    let grandchild: u32 = timeout(Duration::from_secs(2), out.next_line())
        .await??
        .unwrap()
        .parse()?;
    let exit = timeout(Duration::from_secs(3), child.finish(true)).await??;
    use std::os::unix::process::ExitStatusExt;
    assert_eq!(exit.signal(), Some(libc::SIGKILL));
    for p in [pid, grandchild] {
        assert!(!Path::new(&format!("/proc/{p}")).exists())
    }
    Ok(())
}
#[test]
fn protected_media_and_mirror_confusion() {
    let u = parse("https://pixeldrain.com/a").unwrap();
    for s in [
        "#EXT-X-KEY:METHOD=AES-128,URI=\"secret\"",
        "#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES",
        "#EXT-X-MAP:URI=\"data\"",
        "http://example.org/a.ts",
        "https://[::1]/a",
        "//0x7f000001/a",
        "file:///tmp/a",
    ] {
        assert!(
            segments(&u, &format!("#EXTM3U\n{s}\na.ts\n#EXT-X-ENDLIST\n")).is_err(),
            "{s}"
        );
    }
    for s in [
        "https://pixeldrain.com.example.org/a",
        "https://pixeldrain.dev/b",
        "https://pixeldrain.dev/a?token=x",
        "http://pixeldrain.dev/a",
        "https://filester.me/a",
    ] {
        assert!(!mirror(&u, &parse(s).unwrap()))
    }
}
