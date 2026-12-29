"""Prevent the offline transcription entry point from disappearing in Docker."""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_docker_includes_only_required_stt_script_and_checks_it():
    patterns = [line.strip() for line in (ROOT / '.dockerignore').read_text().splitlines()]
    assert 'scripts/' not in patterns
    assert 'scripts/*' in patterns
    assert patterns.index('scripts/*') < patterns.index('!scripts/transcribe_video.py')
    assert [p for p in patterns if p.startswith('!scripts/')] == ['!scripts/transcribe_video.py']
    dockerfile = (ROOT / 'Dockerfile.v2').read_text()
    smoke = 'RUN python3 /bot/scripts/transcribe_video.py --help > /dev/null'
    assert dockerfile.index('COPY . .') < dockerfile.index('USER appuser') < dockerfile.index(smoke)
    assert dockerfile.index(smoke) < dockerfile.index('CMD [')


def test_transcription_cli_runs_with_only_its_runtime_script(tmp_path):
    script = tmp_path / 'scripts' / 'transcribe_video.py'
    script.parent.mkdir()
    shutil.copyfile(ROOT / 'scripts' / script.name, script)
    result = subprocess.run([sys.executable, str(script), '--help'], cwd=tmp_path,
                             capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr
    assert 'usage:' in result.stdout
