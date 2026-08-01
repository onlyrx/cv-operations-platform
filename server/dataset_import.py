import ast
import hashlib
import json
import math
import re
import shutil
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException, UploadFile

from .db import now_iso


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".avi", ".mov", ".mkv", ".webm"}
LABEL_EXTENSIONS = {".txt", ".json", ".xml"}
CLASS_MAP_FILES = {"data.yaml", "data.yml", "dataset.yaml", "dataset.yml", "class_map.json", "classes.json"}
TOKEN_PATTERN = re.compile(r"^DIP-[A-F0-9]{24}$")

def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _clean_scalar(value: str) -> str:
    result = value.strip().strip("\"'")
    return result.split(" #", 1)[0].strip()


def _class_map_from_payload(payload: Any) -> Dict[int, str]:
    if isinstance(payload, dict) and "names" in payload:
        payload = payload["names"]
    if isinstance(payload, list):
        return {index: str(value).strip() for index, value in enumerate(payload) if str(value).strip()}
    if not isinstance(payload, dict):
        return {}
    numeric: Dict[int, str] = {}
    reverse: Dict[int, str] = {}
    for key, value in payload.items():
        if str(key).strip().isdigit():
            numeric[int(str(key).strip())] = str(value).strip()
        elif str(value).strip().isdigit():
            reverse[int(str(value).strip())] = str(key).strip()
    return numeric or reverse


def _parse_class_map(path: Path) -> Dict[int, str]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if path.suffix.lower() == ".json":
        try:
            return _class_map_from_payload(json.loads(text))
        except json.JSONDecodeError as reason:
            raise HTTPException(status_code=422, detail="类别字典 {} 无法解析：{}".format(path.name, reason))
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^\s*names\s*:\s*(.*?)\s*$", line)
        if not match:
            continue
        inline = match.group(1)
        if inline:
            try:
                return _class_map_from_payload(ast.literal_eval(inline))
            except (ValueError, SyntaxError):
                raise HTTPException(status_code=422, detail="{} 的 names 配置无法解析".format(path.name))
        values: Dict[int, str] = {}
        list_index = 0
        base_indent = len(line) - len(line.lstrip())
        for nested in lines[index + 1:]:
            if not nested.strip() or nested.lstrip().startswith("#"):
                continue
            indent = len(nested) - len(nested.lstrip())
            if indent <= base_indent:
                break
            list_match = re.match(r"^\s*-\s*(.+?)\s*$", nested)
            map_match = re.match(r"^\s*(\d+)\s*:\s*(.+?)\s*$", nested)
            if list_match:
                values[list_index] = _clean_scalar(list_match.group(1))
                list_index += 1
            elif map_match:
                values[int(map_match.group(1))] = _clean_scalar(map_match.group(2))
        return {key: value for key, value in values.items() if value}
    return {}


def _ordered_class_names(class_map: Dict[int, str], highest_id: int) -> List[str]:
    if highest_id < 0:
        return []
    return [class_map.get(index, "") for index in range(highest_id + 1)]


def _find_label(image: Path, extract_dir: Path, labels_by_stem: Dict[str, List[Path]]) -> Optional[Path]:
    relative = image.relative_to(extract_dir)
    parts = list(relative.parts)
    lowered = [part.lower() for part in parts]
    if "images" in lowered:
        position = lowered.index("images")
        for suffix in (".txt", ".json", ".xml"):
            candidate_parts = parts[:]
            candidate_parts[position] = "labels"
            candidate_parts[-1] = "{}{}".format(image.stem, suffix)
            candidate = extract_dir.joinpath(*candidate_parts)
            if candidate.is_file():
                return candidate
    candidates = labels_by_stem.get(image.stem.casefold(), [])
    return candidates[0] if len(candidates) == 1 else None


def _parse_yolo_label(path: Path) -> List[Dict[str, Any]]:
    boxes: List[Dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig", errors="replace").splitlines(), start=1):
        parts = line.strip().split()
        if not parts:
            continue
        if len(parts) < 5:
            raise HTTPException(status_code=422, detail="YOLO标注 {} 第{}行字段不足".format(path.name, line_number))
        try:
            class_value = float(parts[0])
            class_id = int(class_value)
            coordinates = [float(value) for value in parts[1:5]]
        except ValueError:
            raise HTTPException(status_code=422, detail="YOLO标注 {} 第{}行包含非数字字段".format(path.name, line_number))
        if class_value != class_id or class_id < 0:
            raise HTTPException(status_code=422, detail="YOLO标注 {} 第{}行类别ID无效".format(path.name, line_number))
        if any(not math.isfinite(value) for value in coordinates):
            raise HTTPException(status_code=422, detail="YOLO标注 {} 第{}行坐标不是有限数字".format(path.name, line_number))
        center_x, center_y, width, height = coordinates
        if not (0 <= center_x <= 1 and 0 <= center_y <= 1 and 0 < width <= 1 and 0 < height <= 1):
            raise HTTPException(status_code=422, detail="YOLO标注 {} 第{}行坐标必须归一化到0-1".format(path.name, line_number))
        boxes.append({"class_id": class_id, "bbox": coordinates})
    return boxes


def _draw_preview(image_path: Path, boxes: List[Dict[str, Any]], class_names: List[str], target: Path) -> bool:
    try:
        import cv2
        image = cv2.imread(str(image_path))
        if image is None:
            return False
        height, width = image.shape[:2]
        for box in boxes:
            center_x, center_y, box_width, box_height = box["bbox"]
            x1 = max(0, int((center_x - box_width / 2) * width))
            y1 = max(0, int((center_y - box_height / 2) * height))
            x2 = min(width - 1, int((center_x + box_width / 2) * width))
            y2 = min(height - 1, int((center_y + box_height / 2) * height))
            class_id = int(box["class_id"])
            label = class_names[class_id] if class_id < len(class_names) and class_names[class_id] else "class {}".format(class_id)
            cv2.rectangle(image, (x1, y1), (x2, y2), (32, 203, 112), 2)
            cv2.putText(image, label, (x1, max(18, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, .55, (32, 203, 112), 2, cv2.LINE_AA)
        target.parent.mkdir(parents=True, exist_ok=True)
        return bool(cv2.imwrite(str(target), image, [cv2.IMWRITE_JPEG_QUALITY, 90]))
    except Exception:
        return False


async def create_archive_preview(
    upload: UploadFile,
    storage_root: Path,
    dataset_id: str,
    project_id: str,
    user_id: str,
    dataset_version: int,
    existing_class_names: List[str],
) -> Dict[str, Any]:
    if Path(upload.filename or "").suffix.lower() != ".zip":
        raise HTTPException(status_code=422, detail="数据集导入仅支持ZIP压缩包")
    token = "DIP-{}".format(uuid.uuid4().hex[:24].upper())
    preview_root = storage_root / "dataset_import_previews" / token
    extract_dir = preview_root / "files"
    archive_path = preview_root / "source.zip"
    extract_dir.mkdir(parents=True, exist_ok=False)
    total_bytes = 0
    archive_digest = hashlib.sha256()
    try:
        with archive_path.open("wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > 5 * 1024 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="数据集压缩包不能超过5GB")
                archive_digest.update(chunk)
                handle.write(chunk)
        try:
            with zipfile.ZipFile(str(archive_path)) as archive:
                members = archive.infolist()
                if len(members) > 200000:
                    raise HTTPException(status_code=413, detail="ZIP文件条目不能超过20万")
                expanded_bytes = sum(max(0, int(member.file_size)) for member in members)
                if expanded_bytes > 20 * 1024 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="ZIP解压后大小不能超过20GB")
                safe_members = []
                for member in members:
                    if member.flag_bits & 0x1:
                        raise HTTPException(status_code=422, detail="不支持加密ZIP文件")
                    resolved = (extract_dir / member.filename).resolve()
                    try:
                        resolved.relative_to(extract_dir.resolve())
                    except ValueError:
                        raise HTTPException(status_code=422, detail="ZIP包含不安全路径")
                    safe_members.append(member)
                archive.extractall(str(extract_dir), members=safe_members)
        except zipfile.BadZipFile:
            raise HTTPException(status_code=422, detail="ZIP文件损坏或格式不正确")

        assets = [asset for asset in extract_dir.rglob("*") if asset.is_file()]
        images = [asset for asset in assets if asset.suffix.lower() in IMAGE_EXTENSIONS]
        videos = [asset for asset in assets if asset.suffix.lower() in VIDEO_EXTENSIONS]
        labels = [asset for asset in assets if asset.suffix.lower() in LABEL_EXTENSIONS]
        if not images and not videos:
            raise HTTPException(status_code=422, detail="压缩包中没有可识别的图片或视频样本")
        class_map_files = [asset for asset in assets if asset.name.lower() in CLASS_MAP_FILES]
        source_class_map: Dict[int, str] = {}
        class_map_source = ""
        for candidate in sorted(class_map_files, key=lambda path: (len(path.parts), path.name)):
            parsed = _parse_class_map(candidate)
            if parsed:
                source_class_map = parsed
                class_map_source = candidate.relative_to(extract_dir).as_posix()
                break
        labels_by_stem: Dict[str, List[Path]] = {}
        for label in labels:
            labels_by_stem.setdefault(label.stem.casefold(), []).append(label)
        yolo_class_counts: Dict[int, int] = {}
        image_entries: List[Dict[str, Any]] = []
        preview_candidates: List[Tuple[Path, List[Dict[str, Any]]]] = []
        unmatched_images: List[str] = []
        for image in images:
            label = _find_label(image, extract_dir, labels_by_stem)
            boxes: List[Dict[str, Any]] = []
            if label and label.suffix.lower() == ".txt":
                boxes = _parse_yolo_label(label)
                for box in boxes:
                    class_id = int(box["class_id"])
                    yolo_class_counts[class_id] = yolo_class_counts.get(class_id, 0) + 1
                if boxes:
                    preview_candidates.append((image, boxes))
            elif not label:
                unmatched_images.append(image.relative_to(extract_dir).as_posix())
            image_entries.append({
                "relative_path": image.relative_to(extract_dir).as_posix(),
                "label_path": label.relative_to(extract_dir).as_posix() if label else "",
                "split": "train" if "train" in {part.lower() for part in image.parts} else "val" if {"val", "valid"} & {part.lower() for part in image.parts} else "test" if "test" in {part.lower() for part in image.parts} else "unassigned",
            })
        highest_id = max(yolo_class_counts, default=-1)
        proposed_class_names = _ordered_class_names(source_class_map, highest_id)
        if highest_id >= 0 and not any(proposed_class_names) and len(existing_class_names) > highest_id:
            proposed_class_names = existing_class_names[:]
        issues: List[str] = []
        if highest_id >= 0 and (len(proposed_class_names) <= highest_id or any(not value for value in proposed_class_names[:highest_id + 1])):
            issues.append("YOLO标注使用类别ID 0-{}，压缩包未提供完整类别字典，请按ID顺序补齐名称".format(highest_id))
        if existing_class_names and proposed_class_names:
            for class_id in yolo_class_counts:
                if class_id < len(existing_class_names) and class_id < len(proposed_class_names) and existing_class_names[class_id] != proposed_class_names[class_id]:
                    issues.append("类别{}冲突：当前数据集为 {}，压缩包为 {}".format(class_id, existing_class_names[class_id], proposed_class_names[class_id]))
        if len(set(value.casefold() for value in proposed_class_names if value)) != len([value for value in proposed_class_names if value]):
            issues.append("类别名称不能重复")
        preview_items: List[Dict[str, Any]] = []
        for index, (image, boxes) in enumerate(preview_candidates[:5], start=1):
            filename = "preview-{}.jpg".format(index)
            if _draw_preview(image, boxes, proposed_class_names, preview_root / "previews" / filename):
                preview_items.append({
                    "filename": image.relative_to(extract_dir).as_posix(),
                    "box_count": len(boxes),
                    "content_uri": "/api/datasets/{}/import-archive/previews/{}/{}".format(dataset_id, token, filename),
                })
        metadata = {
            "preview_token": token,
            "dataset_id": dataset_id,
            "project_id": project_id,
            "user_id": user_id,
            "dataset_version": dataset_version,
            "source_filename": Path(upload.filename or "dataset.zip").name,
            "archive_bytes": total_bytes,
            "archive_sha256": archive_digest.hexdigest(),
            "created_at": now_iso(),
            "expires_at": (datetime.utcnow() + timedelta(hours=2)).replace(microsecond=0).isoformat() + "Z",
            "images": len(images),
            "videos": len(videos),
            "labels": len(labels),
            "image_entries": image_entries,
            "video_entries": [asset.relative_to(extract_dir).as_posix() for asset in videos],
            "source_class_map": {str(key): value for key, value in sorted(source_class_map.items())},
            "class_map_source": class_map_source,
            "proposed_class_names": proposed_class_names,
            "yolo_class_counts": {str(key): value for key, value in sorted(yolo_class_counts.items())},
            "unmatched_images": unmatched_images,
            "issues": issues,
            "preview": preview_items,
        }
        (preview_root / "preview.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "preview_token": token,
            "expires_at": metadata["expires_at"],
            "summary": {"images": len(images), "videos": len(videos), "labels": len(labels), "unmatched_images": len(unmatched_images)},
            "class_map_source": class_map_source,
            "class_names": proposed_class_names,
            "class_counts": metadata["yolo_class_counts"],
            "requires_class_confirmation": highest_id >= 0,
            "issues": issues,
            "can_confirm": not issues,
            "preview": preview_items,
        }
    except Exception:
        shutil.rmtree(preview_root, ignore_errors=True)
        raise


def load_archive_preview(storage_root: Path, token: str) -> Tuple[Path, Dict[str, Any]]:
    if not TOKEN_PATTERN.fullmatch(token):
        raise HTTPException(status_code=404, detail="导入预检不存在或已失效")
    root = (storage_root / "dataset_import_previews" / token).resolve()
    expected_root = (storage_root / "dataset_import_previews").resolve()
    try:
        root.relative_to(expected_root)
    except ValueError:
        raise HTTPException(status_code=404, detail="导入预检不存在或已失效")
    metadata_path = root / "preview.json"
    if not metadata_path.is_file():
        raise HTTPException(status_code=404, detail="导入预检不存在或已失效")
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise HTTPException(status_code=409, detail="导入预检元数据损坏，请重新预检")
    expires_at = datetime.fromisoformat(str(metadata["expires_at"]).replace("Z", "+00:00"))
    if expires_at.timestamp() < datetime.now().timestamp():
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(status_code=410, detail="导入预检已超过2小时，请重新上传")
    return root, metadata


def prepare_archive_confirmation(
    storage_root: Path,
    token: str,
    dataset_id: str,
    project_id: str,
    user_id: str,
    current_version: int,
    existing_labels: Dict[str, int],
    submitted_class_names: List[str],
) -> Dict[str, Any]:
    preview_root, metadata = load_archive_preview(storage_root, token)
    if metadata.get("dataset_id") != dataset_id or metadata.get("project_id") != project_id or metadata.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="该导入预检不属于当前用户或数据集")
    if int(metadata.get("dataset_version", 0)) != current_version:
        raise HTTPException(status_code=409, detail="数据集版本已变化，请重新预检后导入")
    issues = list(metadata.get("issues", []))
    class_counts = {int(key): int(value) for key, value in dict(metadata.get("yolo_class_counts", {})).items()}
    highest_id = max(class_counts, default=-1)
    class_names = [str(value).strip() for value in submitted_class_names]
    if highest_id >= 0:
        if len(class_names) <= highest_id or any(not value for value in class_names[:highest_id + 1]):
            raise HTTPException(status_code=422, detail="请按类别ID顺序确认0-{}的全部类别名称".format(highest_id))
        if len(set(value.casefold() for value in class_names)) != len(class_names):
            raise HTTPException(status_code=422, detail="类别名称不能重复")
        existing_names = list(existing_labels.keys())
        for class_id in class_counts:
            if class_id < len(existing_names) and existing_names[class_id] != class_names[class_id]:
                raise HTTPException(status_code=422, detail="类别{}必须保持为 {}，不能改为 {}".format(class_id, existing_names[class_id], class_names[class_id]))
        source_map = {int(key): str(value) for key, value in dict(metadata.get("source_class_map", {})).items()}
        for class_id, source_name in source_map.items():
            if class_id in class_counts and class_names[class_id] != source_name:
                raise HTTPException(status_code=422, detail="类别{}与压缩包字典不一致：应为 {}".format(class_id, source_name))
    if issues:
        unresolved = [issue for issue in issues if not issue.startswith("YOLO标注使用类别ID")]
        if unresolved:
            raise HTTPException(status_code=422, detail="；".join(unresolved))
    next_version = current_version + 1
    target_root = storage_root / "dataset_artifacts" / dataset_id / "v{}".format(next_version)
    if target_root.exists():
        raise HTTPException(status_code=409, detail="目标数据集版本目录已存在，请检查并发导入")
    target_root.mkdir(parents=True, exist_ok=False)
    try:
        shutil.move(str(preview_root / "source.zip"), str(target_root / "source.zip"))
        shutil.move(str(preview_root / "files"), str(target_root / "files"))
    except Exception:
        shutil.rmtree(target_root, ignore_errors=True)
        raise
    sample_records: List[Dict[str, Any]] = []
    for entry in metadata.get("image_entries", []):
        relative = Path(str(entry["relative_path"]))
        asset = target_root / "files" / relative
        label_relative = str(entry.get("label_path", ""))
        label_uri = (Path("v{}".format(next_version)) / "files" / label_relative).as_posix() if label_relative else ""
        sample_records.append({
            "id": "SMP-{}".format(uuid.uuid4().hex[:8].upper()),
            "media_type": "image",
            "uri": (Path("v{}".format(next_version)) / "files" / relative).as_posix(),
            "sha256": _sha256_file(asset),
            "label_uri": label_uri,
            "split": str(entry.get("split", "unassigned")),
            "metadata": {"filename": asset.name, "size_bytes": asset.stat().st_size, "added_in_version": next_version, "annotation_format": "yolo" if Path(label_relative).suffix.lower() == ".txt" else Path(label_relative).suffix.lower().lstrip(".") or "none"},
        })
    for relative_value in metadata.get("video_entries", []):
        relative = Path(str(relative_value))
        asset = target_root / "files" / relative
        sample_records.append({
            "id": "SMP-{}".format(uuid.uuid4().hex[:8].upper()),
            "media_type": "video",
            "uri": (Path("v{}".format(next_version)) / "files" / relative).as_posix(),
            "sha256": _sha256_file(asset),
            "label_uri": "",
            "split": "unassigned",
            "metadata": {"filename": asset.name, "size_bytes": asset.stat().st_size, "added_in_version": next_version, "annotation_format": "none"},
        })
    updated_labels = dict(existing_labels)
    for class_id, count in class_counts.items():
        label = class_names[class_id]
        updated_labels[label] = int(updated_labels.get(label, 0)) + count
    return {
        "preview_root": preview_root,
        "target_root": target_root,
        "metadata": metadata,
        "class_names": class_names,
        "updated_labels": updated_labels,
        "sample_records": sample_records,
        "next_version": next_version,
    }


def cleanup_archive_preview(preview_root: Path) -> None:
    shutil.rmtree(preview_root, ignore_errors=True)
