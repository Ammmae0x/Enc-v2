"""Build a disposable RPC runner around the V3 Gate and SQLite session."""

from pathlib import Path
import json
import tempfile
import subprocess
import shutil
import sys

repo = Path(__file__).resolve().parents[1]
v3 = repo / "v3"
m1 = repo / "milestone1"
target = repo / "milestone2/target"
mode = sys.argv[1:] or ["replay"]
assert mode in (["replay"], ["large"])
meta = json.loads(
    subprocess.check_output(
        ["cargo", "metadata", "--locked", "--format-version=1"], cwd=v3
    )
)
(sender,) = [
    Path(p["manifest_path"]).parent
    for p in meta["packages"]
    if p["name"] == "grammers-mtsender"
]
with tempfile.TemporaryDirectory(dir=target) as work:
    tmp = Path(work)
    shutil.copytree(sender, tmp / "sender")
    with (tmp / "sender/src/sender_pool.rs").open("a") as out:
        out.write((m1 / "fixture_runner.rs").read_text())
    manifest = (
        (v3 / "Cargo.toml")
        .read_text()
        .replace('name = "enc-v3"', 'name = "enc-rpc-replay"')
        .replace('path="../milestone2"', f'path="{repo}/milestone2"')
        .replace(
            'grammers-tl-types="=0.12.0"',
            'grammers-tl-types={version="=0.12.0",features=["deserializable-functions"]}',
        )
    )
    (tmp / "Cargo.toml").write_text(
        manifest + '\n[patch.crates-io]\ngrammers-mtsender={path="sender"}\n'
    )
    shutil.copy(v3 / "Cargo.lock", tmp)
    shutil.copytree(m1 / "src", tmp / "src")
    shutil.copytree(m1 / "fixtures", tmp / "fixtures")
    (tmp / "build.rs").write_text(
        'fn main(){println!("cargo:rustc-check-cfg=cfg(replay)");println!("cargo:rustc-cfg=replay");}'
    )
    src = tmp / "src/main.rs"
    code = src.read_text()
    code = code.replace("    storages::MemorySession,", "    Session,")
    code = code.replace(
        "fn pool(api: i32)", "fn pool(api: i32, session: Arc<session::BotSession>)"
    ).replace("Arc::new(MemorySession::default())", "session")
    code = (
        code.replace(
            'if arg == "idle" {',
            'let path = std::path::Path::new("session.db"); let session = Arc::new(session::BotSession::open(path).await?); if arg == "idle" {',
        )
        .replace("pool(1);", "pool(1,session);")
        .replace("pool(cfg.api);", "pool(cfg.api,session.clone());")
    )
    code = code.replace(
        "let result = timeout(Duration::from_secs(1200), async {",
        "let result = telegram::Gate::new(2).submit(async move {Ok(timeout(Duration::from_secs(1200), async {",
    )
    code = code.replace(
        "    .await;\n    #[cfg(not(replay))]\n    let logout",
        "    .await)}).await?;\n    #[cfg(not(replay))]\n    let logout",
    )
    code = code.replace(
        "    result??;",
        '    result??; session.checkpoint().await?; let restored=session::BotSession::open(path).await?; assert_eq!(restored.home_dc_id()?,4); println!("sqlite_dc_restored=true");',
    )
    src.write_text(
        code
        + f'\n#[path="{v3}/src/session.rs"] mod session;\n#[allow(dead_code)] #[path="{v3}/src/telegram.rs"] mod telegram;\n'
    )
    subprocess.run(
        ["cargo", "build", "--offline", "-j2", "--target-dir", target],
        cwd=tmp,
        check=True,
    )
    subprocess.run(
        [target / "debug/enc-rpc-replay", *mode],
        cwd=tmp,
        env={},
        check=True,
        timeout=1300,
    )
