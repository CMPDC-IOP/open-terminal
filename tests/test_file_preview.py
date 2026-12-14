import asyncio
from pathlib import Path


def test_concurrent_previews_use_separate_libreoffice_profiles(monkeypatch):
    from open_terminal import env

    monkeypatch.setattr(env, "API_KEY", "fixture-key")
    from open_terminal import main

    profiles = set()

    async def convert(command, **options):
        outdir = Path(command[command.index("--outdir") + 1])
        profile = outdir / "profile"
        assert f"-env:UserInstallation={profile.as_uri()}" in command
        profiles.add(profile)
        await asyncio.sleep(0)

    monkeypatch.setattr(main.shutil, "which", lambda name: "soffice")
    monkeypatch.setattr(main, "run_worker", convert)

    async def preview():
        await asyncio.gather(main._preview_pdf("slides.pptx"), main._preview_pdf("notes.docx"))

    asyncio.run(preview())
    assert len(profiles) == 2
