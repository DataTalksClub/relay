"""Run the actual promotion selector without a repository checkout."""

import json
import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest
import yaml


@pytest.mark.parametrize("selection", ["recent", "exact", "mismatched_artifact", "predates_cli_owned_layouts"])
def test_selector_downloads_proof_without_a_checkout(tmp_path, selection):
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/deploy-prod.yml").read_text()
    read_only_layouts_sha = yaml.safe_load(workflow)["env"]["READ_ONLY_LAYOUTS_SHA"]
    script = dedent(workflow.split("        run: |\n", 1)[1].split("\n  promote:", 1)[0])
    script = script.replace("${{ inputs.confirm_production }}", "true")
    release = {
        "image_tag": "20261024-043838-c94d09e",
        "source_sha": "c94d09ec50c4e0fd6f2a596c95ea9351d513c324",
        "dev_run_id": "40062815554",
    }
    gh = tmp_path / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "release = json.loads(os.environ['TEST_RELEASE'])\n"
        "if args[0] == 'api' and args[1].endswith('/deploy-dev.yml'):\n"
        "    print(394016088)\n"
        "elif args[0] == 'api' and args[1].endswith('/runs/' + release['dev_run_id']):\n"
        "    print(json.dumps({'id': int(release['dev_run_id']), 'head_sha': release['source_sha'], "
        "'head_branch': 'main', 'workflow_id': 394016088, 'conclusion': 'success'}))\n"
        "elif args[0] == 'api' and '/runs?' in args[1]:\n"
        "    print(json.dumps([{'id': release['dev_run_id'], 'head_sha': release['source_sha']}]))\n"
        "elif args[0] == 'api' and '/compare/' in args[1]:\n"
        "    repo = os.environ['GITHUB_REPOSITORY']\n"
        "    base = os.environ['READ_ONLY_LAYOUTS_SHA']\n"
        "    assert args[1] == f\"repos/{repo}/compare/{base}...{release['source_sha']}\", args\n"
        "    print(os.environ['TEST_COMPARE_STATUS'])  # gh api --jq prints strings raw\n"
        "elif args[:2] == ['run', 'download']:\n"
        "    assert '--repo' in args, 'artifact download requires a repository without a checkout'\n"
        "    assert args[args.index('--repo') + 1] == os.environ['GITHUB_REPOSITORY']\n"
        "    dest = Path(args[args.index('-D') + 1])\n"
        "    if os.environ['TEST_SELECTION'] == 'mismatched_artifact':\n"
        "        release['dev_run_id'] = '123'\n"
        "    (dest / 'dev-release.json').write_text(json.dumps(release))\n"
        "else:\n"
        "    raise AssertionError(args)\n"
    )
    gh.chmod(0o755)
    output = tmp_path / "outputs"
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
           "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "DataTalksClub/relay",
           "GITHUB_OUTPUT": str(output), "IMAGE_TAG_INPUT": release["image_tag"],
           "TEST_RELEASE": json.dumps(release), "TEST_SELECTION": selection,
           "READ_ONLY_LAYOUTS_SHA": read_only_layouts_sha,
           "TEST_COMPARE_STATUS": "behind" if selection == "predates_cli_owned_layouts" else "ahead"}
    if selection != "recent":
        env["DEV_RUN_INPUT"] = release["dev_run_id"]
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    if selection == "mismatched_artifact":
        assert result.returncode != 0
        assert "no matching successful deploy-dev run" in result.stderr
        assert not output.exists()
        return
    if selection == "predates_cli_owned_layouts":
        # Incompatible rollback: the dev-proven but older release is refused
        # before anything is written for the promote job.
        assert result.returncode != 0
        assert f"image_tag {release['image_tag']} ({release['source_sha'][:7]}) predates CLI-owned email layouts" in result.stderr
        assert f"Promote {read_only_layouts_sha[:7]} or a later release" in result.stderr
        assert not output.exists()
        return
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Promoting dev-proven release:" in result.stdout
    assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == release
