"""Exercise the real organizer on local sample assets, never Telegram fixtures.

The supplied video/photo are real input files; source identifiers deliberately
say local-acceptance, so this cannot be mistaken for a verified channel fetch.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from organizer import OrganizerEngine


def digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True)
    parser.add_argument("--poster", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    video, poster = Path(args.video).resolve(), Path(args.poster).resolve()
    assert video.is_file() and poster.is_file(), "Real sample assets are required"
    engine = OrganizerEngine(args.state_dir)
    caption = "日常\n\n社区作者： #小智\n\n日常玩耍。。。"
    message = {
        "chat_id": "local-acceptance",
        "chat_title": "Local acceptance sample (not a monitored channel)",
        "message_id": 1,
        "media_group_id": "sample-real-assets",
        "caption": caption,
        "source_kind": "local_acceptance",
        "media": [
            {"id": "1", "type": "photo", "file_name": poster.name, "mime_type": "image/jpeg", "size": poster.stat().st_size},
            {"id": "2", "type": "video", "file_name": video.name, "mime_type": "video/mp4", "size": video.stat().st_size},
        ],
    }
    preview = engine.preview("emby", message)
    assert preview["metadata"]["title"] == "日常", preview
    assert preview["metadata"]["author"] == "小智", preview
    assert preview["metadata"]["plot"] == "日常玩耍。。。", preview
    manifest = engine.organize("emby", message, {"1": str(poster), "2": str(video)}, args.output_dir)
    assert len(manifest["items"]) == 1, manifest
    item = manifest["items"][0]
    directory = Path(item["directory"])
    output_root = Path(args.output_dir).resolve()
    assert directory.resolve().is_relative_to(output_root)
    assert directory.parent.name == "小智", directory
    generated_videos = [p for p in directory.iterdir() if p.suffix.lower() == video.suffix.lower()]
    assert len(generated_videos) == 1, generated_videos
    assert generated_videos[0].name == "日常" + video.suffix, generated_videos[0]
    assert digest(generated_videos[0]) == digest(video), "Video bytes changed"
    assert digest(directory / "poster.jpg") == digest(poster), "Poster bytes changed"
    document = ET.parse(item["nfo"]).getroot()
    assert document.tag == "movie"
    assert document.findtext("title") == "日常"
    assert document.findtext("plot") == "日常玩耍。。。"
    assert document.findtext("director") == "小智"
    assert document.findtext("actor/name") == "小智"
    assert document.find("tmdbid") is None, "Do not invent TMDB identifiers"
    assert (directory / "message.txt").read_text(encoding="utf-8") == caption
    original = json.loads((directory / "message.json").read_text(encoding="utf-8"))
    assert original, "Message JSON must not be empty"
    repeat = engine.organize("emby", message, {"1": str(poster), "2": str(video)}, args.output_dir)
    assert repeat["items"][0]["directory"] == item["directory"], "Repeat import created another work"
    report = {
        "source_kind": "local_acceptance_not_live_telegram",
        "passed": True,
        "source_video": str(video),
        "source_poster": str(poster),
        "work_directory": str(directory),
        "files": sorted(p.name for p in directory.iterdir()),
        "video_sha256": digest(generated_videos[0]),
        "poster_sha256": digest(directory / "poster.jpg"),
        "title": document.findtext("title"),
        "author": document.findtext("director"),
        "plot": document.findtext("plot"),
        "plugin_version": manifest.get("plugin_version"),
        "idempotent": True,
    }
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
