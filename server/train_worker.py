import argparse
import itertools
import json
import os
import random
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(temporary), str(path))


def read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def status(config: Dict[str, Any], phase: str, progress: int, **extra: Any) -> None:
    status_path = Path(config["status_path"])
    payload = read_json(status_path)
    payload.update({"status": "running", "phase": phase, "progress": progress, "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"), **extra})
    write_json(status_path, payload)
    print("[{}%] {}".format(progress, phase), flush=True)


def prediction_history(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    values = read_json(Path(config["status_path"])).get("sample_predictions")
    return [item for item in values[-6:] if isinstance(item, dict)] if isinstance(values, list) else []


def merge_prediction(items: List[Dict[str, Any]], prediction: Dict[str, Any]) -> List[Dict[str, Any]]:
    preview_id = str(prediction.get("id", ""))
    return [*[item for item in items if str(item.get("id", "")) != preview_id], prediction][-6:]


def checkpoint_record(path: Path, trainer: str, completed_units: int, total_units: int) -> Dict[str, Any]:
    return {
        "path": str(path.resolve()),
        "trainer": trainer,
        "completed_units": completed_units,
        "total_units": total_units,
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def first_image(dataset_root: Path) -> Path:
    for suffix in ("*.jpg", "*.jpeg", "*.png", "*.bmp", "*.webp"):
        match = next(dataset_root.rglob(suffix), None)
        if match:
            return match
    raise RuntimeError("数据集中没有可用于训练的图片")


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ).strip()
    return ""


def multimodal_samples(dataset_root: Path, manifest_path: str) -> List[Dict[str, str]]:
    configured_manifest = Path(manifest_path) if manifest_path else None
    manifest = configured_manifest if configured_manifest and configured_manifest.is_file() else next(
        (path for path in [dataset_root / "train.jsonl", dataset_root / "metadata.jsonl"] if path.is_file()),
        None,
    )
    if not manifest:
        raise RuntimeError("多模态训练清单不存在，不能用统一提示词替代真实图文标注")

    samples: List[Dict[str, str]] = []
    for line_number, raw_line in enumerate(manifest.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            item = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise RuntimeError("{} 第 {} 行不是有效JSON".format(manifest.name, line_number)) from exc
        image_value = item.get("image")
        if not image_value and isinstance(item.get("images"), list) and item["images"]:
            image_value = item["images"][0]
        image_path = Path(str(image_value or ""))
        if not image_path.is_absolute():
            image_path = dataset_root / image_path
        messages = item.get("messages") if isinstance(item.get("messages"), list) else []
        prompt = str(item.get("prompt", "")).strip()
        response = str(item.get("response", "")).strip()
        if messages:
            prompt = prompt or next((_message_text(message.get("content")) for message in messages if isinstance(message, dict) and message.get("role") == "user"), "")
            response = response or next((_message_text(message.get("content")) for message in reversed(messages) if isinstance(message, dict) and message.get("role") == "assistant"), "")
        if not image_path.is_file():
            raise RuntimeError("图文样本图片不存在：{}".format(image_path))
        if not prompt or not response:
            raise RuntimeError("{} 第 {} 行缺少prompt/response".format(manifest.name, line_number))
        samples.append({"image": str(image_path), "prompt": prompt, "response": response})
    if not samples:
        raise RuntimeError("{} 中没有可训练的图文样本".format(manifest.name))
    return samples


def yolo_train(config: Dict[str, Any]) -> Dict[str, Any]:
    import torch
    import yaml
    from ultralytics import YOLO

    dataset_root = Path(config["dataset_root"])
    output_dir = Path(config["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    first_image(dataset_root)
    images_roots = [dataset_root / "images", *dataset_root.rglob("images")]
    images_root = next(
        (
            root
            for root in reversed(images_roots)
            if root.is_dir() and any(root.rglob("*.jpg"))
        ),
        dataset_root / "images",
    )
    candidates = [images_root / "train", images_root / "test", images_root / "val", images_root]
    train_dir = next((path for path in candidates if path.is_dir() and any(path.rglob("*.jpg"))), None)
    if not train_dir:
        train_dir = first_image(dataset_root).parent
    val_dir = next((path for path in [images_root / "val", images_root / "test", train_dir] if path.is_dir()), train_dir)
    data_yaml = output_dir / "dataset.yaml"
    names: List[str] = [str(item) for item in config.get("class_names", ["smoke"])]
    data_yaml.write_text(yaml.safe_dump({"path": str(dataset_root), "train": str(train_dir), "val": str(val_dir), "names": dict(enumerate(names))}, allow_unicode=True), encoding="utf-8")
    model_source = str(config.get("model_artifact", "")).strip()
    if model_source.startswith("file://"):
        model_source = model_source[7:]
    resume_info = config.get("resume") if isinstance(config.get("resume"), dict) else {}
    resume_path = Path(str(resume_info.get("path", ""))) if resume_info.get("path") else None
    if resume_path and resume_path.is_file():
        model_source = str(resume_path)
    if not model_source or not Path(model_source).is_file():
        raise RuntimeError("YOLO基础模型文件不存在，已阻止自动替换为其他模型：{}".format(model_source or "未配置"))
    status(config, "加载YOLO检查点" if resume_path else "加载YOLO基础模型", 12)
    model = YOLO(model_source)
    total_epochs = max(1, int(config["epochs"]))
    preview_interval = max(1, int(config.get("checkpoint_interval", max(1, total_epochs // 5))))
    preview_image = first_image(dataset_root)
    preview_dir = output_dir / "previews"
    preview_dir.mkdir(parents=True, exist_ok=True)
    predictions = prediction_history(config)

    def on_epoch_end(trainer: Any) -> None:
        epoch = int(getattr(trainer, "epoch", 0)) + 1
        status(config, "训练 Epoch {}/{}".format(epoch, total_epochs), min(88, 20 + round(epoch / total_epochs * 68)))

    def on_model_save(trainer: Any) -> None:
        nonlocal predictions
        epoch = int(getattr(trainer, "epoch", 0)) + 1
        checkpoint_path = Path(str(getattr(trainer, "last", output_dir / "run" / "weights" / "last.pt")))
        if not checkpoint_path.is_file():
            return
        checkpoint = checkpoint_record(checkpoint_path, "yolo", epoch, total_epochs)
        should_preview = epoch == 1 or epoch >= total_epochs or epoch % preview_interval == 0
        if should_preview:
            preview_id = "epoch-{}".format(epoch)
            annotated_path = preview_dir / "{}.jpg".format(preview_id)
            preview: Dict[str, Any] = {
                "id": preview_id,
                "stage": "Epoch {}/{}".format(epoch, total_epochs),
                "completed_units": epoch,
                "total_units": total_epochs,
                "source_path": str(preview_image.resolve()),
                "annotated_path": "",
                "detections": [],
            }
            try:
                inference_model = YOLO(str(checkpoint_path))
                prediction = inference_model.predict(
                    source=str(preview_image), imgsz=int(config["imgsz"]),
                    device=0 if torch.cuda.is_available() else "cpu", verbose=False,
                )[0]
                prediction.save(filename=str(annotated_path))
                boxes = getattr(prediction, "boxes", None)
                if boxes is not None:
                    names_map = getattr(prediction, "names", {}) or {}
                    xyxy_values = boxes.xyxy.detach().cpu().tolist()
                    confidences = boxes.conf.detach().cpu().tolist()
                    classes = boxes.cls.detach().cpu().tolist()
                    detections = []
                    for xyxy, confidence, class_id in zip(xyxy_values, confidences, classes):
                        class_index = int(class_id)
                        if isinstance(names_map, dict):
                            label = str(names_map.get(class_index, class_index))
                        else:
                            label = str(names_map[class_index]) if class_index < len(names_map) else str(class_index)
                        detections.append({"label": label, "confidence": round(float(confidence), 6), "bbox": [round(float(value), 2) for value in xyxy]})
                    preview["detections"] = detections[:20]
                preview["annotated_path"] = str(annotated_path.resolve())
            except Exception as exc:
                preview["error"] = "样本预测失败：{}".format(exc)[:500]
            predictions = merge_prediction(predictions, preview)
        status(
            config,
            "已保存检查点 Epoch {}/{}".format(epoch, total_epochs),
            min(90, 20 + round(epoch / total_epochs * 68)),
            checkpoint=checkpoint,
            sample_predictions=predictions,
        )

    model.add_callback("on_train_epoch_end", on_epoch_end)
    model.add_callback("on_model_save", on_model_save)
    status(config, "开始YOLO训练", 18)
    if resume_path and resume_path.is_file():
        results = model.train(resume=True, device=0 if torch.cuda.is_available() else "cpu", workers=0, plots=True, verbose=True)
    else:
        results = model.train(
            data=str(data_yaml), epochs=total_epochs, batch=int(config["batch"]), imgsz=int(config["imgsz"]),
            device=0 if torch.cuda.is_available() else "cpu", workers=0, project=str(output_dir), name="run",
            exist_ok=True, plots=True, val=True, cache=False, verbose=True,
        )
    status(config, "汇总训练指标", 94)
    metrics = {str(key): float(value) for key, value in (getattr(results, "results_dict", {}) or {}).items() if isinstance(value, (int, float))}
    metrics.update({"epochs": total_epochs, "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"})
    artifact_paths = [output_dir / "run" / "weights" / "best.pt", output_dir / "run" / "weights" / "last.pt", output_dir / "run" / "results.csv", output_dir / "run" / "results.png"]
    artifacts = [{"name": path.name, "type": path.suffix.lstrip("."), "uri": str(path), "size": path.stat().st_size} for path in artifact_paths if path.is_file()]
    return {"metrics": metrics, "artifacts": artifacts, "sample_predictions": predictions}


def multimodal_train(config: Dict[str, Any]) -> Dict[str, Any]:
    import torch
    from PIL import Image
    from peft import LoraConfig, PeftModel, get_peft_model
    from transformers import AutoProcessor
    try:
        from transformers import AutoModelForImageTextToText as AutoVisionModel
    except ImportError:
        from transformers import AutoModelForVision2Seq as AutoVisionModel

    dataset_root = Path(config["dataset_root"])
    samples = multimodal_samples(dataset_root, str(config.get("manifest_path", "")))
    output_dir = Path(config["output_dir"])
    adapter_dir = output_dir / "adapter"
    checkpoint_dir = output_dir / "checkpoint"
    output_dir.mkdir(parents=True, exist_ok=True)
    model_id = str(config.get("base_model") or "").strip()
    if not model_id:
        raise RuntimeError("多模态基础模型地址未配置，已阻止自动替换为其他模型")
    resume_info = config.get("resume") if isinstance(config.get("resume"), dict) else {}
    resume_state_path = Path(str(resume_info.get("path", ""))) if resume_info.get("path") else None
    if resume_state_path and resume_state_path.is_file():
        checkpoint_dir = resume_state_path.parent
    dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float32
    status(config, "加载多模态检查点" if resume_state_path else "下载并加载多模态模型", 10)
    processor = AutoProcessor.from_pretrained(model_id)
    model = AutoVisionModel.from_pretrained(model_id, dtype=dtype, low_cpu_mem_usage=True)
    if torch.cuda.is_available():
        model = model.to("cuda")
    initial_adapter = Path(str(config.get("initial_adapter", ""))) if config.get("initial_adapter") else None
    if resume_state_path and (checkpoint_dir / "adapter_config.json").is_file():
        status(config, "恢复LoRA适配器", 42)
        model = PeftModel.from_pretrained(model, str(checkpoint_dir), is_trainable=True)
    elif initial_adapter and initial_adapter.is_dir() and (initial_adapter / "adapter_config.json").is_file():
        status(config, "加载已有LoRA适配器", 42)
        model = PeftModel.from_pretrained(model, str(initial_adapter), is_trainable=True)
    else:
        status(config, "注入LoRA适配器", 48)
        lora_rank = max(1, min(256, int(config.get("lora_rank", 4))))
        model = get_peft_model(model, LoraConfig(r=lora_rank, lora_alpha=lora_rank * 2, lora_dropout=0.05, bias="none", target_modules="all-linear"))
    model.train()
    learning_rate = max(0.0000001, min(1.0, float(config.get("learning_rate", 0.0002))))
    optimizer = torch.optim.AdamW([parameter for parameter in model.parameters() if parameter.requires_grad], lr=learning_rate)
    losses: List[float] = []
    steps = int(config.get("max_steps", 1))
    start_step = 0
    if resume_state_path and resume_state_path.is_file():
        try:
            saved_state = torch.load(str(resume_state_path), map_location=model.device, weights_only=True)
        except TypeError:
            saved_state = torch.load(str(resume_state_path), map_location=model.device)
        if not isinstance(saved_state, dict):
            raise RuntimeError("多模态检查点状态无效")
        start_step = max(0, min(steps, int(saved_state.get("step", 0))))
        saved_losses = saved_state.get("losses")
        losses = [float(value) for value in saved_losses if isinstance(value, (int, float))] if isinstance(saved_losses, list) else []
        if isinstance(saved_state.get("optimizer"), dict):
            optimizer.load_state_dict(saved_state["optimizer"])
    shuffled = list(samples)
    random.Random(20260724).shuffle(shuffled)
    sample_iterator = itertools.cycle(shuffled)
    for _ in range(start_step):
        next(sample_iterator)
    seen_images = set()
    predictions = prediction_history(config)
    checkpoint_interval = max(1, int(config.get("checkpoint_interval", max(1, steps // 5))))

    def save_checkpoint(completed_steps: int) -> Path:
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        model.save_pretrained(str(checkpoint_dir), safe_serialization=True)
        processor.save_pretrained(str(checkpoint_dir))
        state_path = checkpoint_dir / "trainer-state.pt"
        temporary = state_path.with_suffix(".pt.tmp")
        torch.save({"step": completed_steps, "optimizer": optimizer.state_dict(), "losses": losses[-20:]}, str(temporary))
        os.replace(str(temporary), str(state_path))
        return state_path

    def sample_prediction(sample: Dict[str, str], completed_steps: int) -> Dict[str, Any]:
        user_messages = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": sample["prompt"]}]}]
        prompt_text = processor.apply_chat_template(user_messages, add_generation_prompt=True)
        with Image.open(sample["image"]) as source_image:
            image = source_image.convert("RGB")
            inputs = processor(text=[prompt_text], images=[image], return_tensors="pt")
        inputs = {key: value.to(model.device) if hasattr(value, "to") else value for key, value in inputs.items()}
        input_length = int(inputs["input_ids"].shape[1])
        model.eval()
        try:
            with torch.no_grad():
                generated = model.generate(**inputs, max_new_tokens=96, do_sample=False)
            prediction_text = processor.batch_decode(generated[:, input_length:], skip_special_tokens=True)[0].strip()
        finally:
            model.train()
        return {
            "id": "step-{}".format(completed_steps),
            "stage": "Step {}/{}".format(completed_steps, steps),
            "completed_units": completed_steps,
            "total_units": steps,
            "source_path": str(Path(sample["image"]).resolve()),
            "annotated_path": "",
            "prompt": sample["prompt"],
            "prediction": prediction_text,
            "expected": sample["response"],
        }

    for step in range(start_step, steps):
        sample = next(sample_iterator)
        seen_images.add(sample["image"])
        status(config, "多模态LoRA训练 {}/{}".format(step + 1, steps), 55 + round(step / max(1, steps) * 32), metrics={"loss": losses[-1] if losses else 0})
        user_messages = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": sample["prompt"]}]}]
        messages = [*user_messages, {"role": "assistant", "content": [{"type": "text", "text": sample["response"]}]}]
        prompt_text = processor.apply_chat_template(user_messages, add_generation_prompt=True)
        full_text = processor.apply_chat_template(messages, add_generation_prompt=False)
        with Image.open(sample["image"]) as source_image:
            image = source_image.convert("RGB")
            inputs = processor(text=[full_text], images=[image], return_tensors="pt")
            prompt_inputs = processor(text=[prompt_text], images=[image], return_tensors="pt")
        inputs = {key: value.to(model.device) if hasattr(value, "to") else value for key, value in inputs.items()}
        labels = inputs["input_ids"].clone()
        prompt_length = min(int(prompt_inputs["input_ids"].shape[1]), int(labels.shape[1]))
        labels[:, :prompt_length] = -100
        if getattr(processor, "tokenizer", None) and processor.tokenizer.pad_token_id is not None:
            labels[labels == processor.tokenizer.pad_token_id] = -100
        optimizer.zero_grad(set_to_none=True)
        output = model(**inputs, labels=labels)
        loss = output.loss
        loss.backward()
        optimizer.step()
        losses.append(float(loss.detach().cpu()))
        completed_steps = step + 1
        if completed_steps == 1 or completed_steps >= steps or completed_steps % checkpoint_interval == 0:
            state_path = save_checkpoint(completed_steps)
            try:
                predictions = merge_prediction(predictions, sample_prediction(samples[0], completed_steps))
            except Exception as exc:
                predictions = merge_prediction(predictions, {
                    "id": "step-{}".format(completed_steps),
                    "stage": "Step {}/{}".format(completed_steps, steps),
                    "completed_units": completed_steps,
                    "total_units": steps,
                    "source_path": str(Path(samples[0]["image"]).resolve()),
                    "annotated_path": "",
                    "prompt": samples[0]["prompt"],
                    "expected": samples[0]["response"],
                    "prediction": "",
                    "error": "样本预测失败：{}".format(exc)[:500],
                })
            status(
                config,
                "已保存检查点 Step {}/{}".format(completed_steps, steps),
                min(92, 55 + round(completed_steps / max(1, steps) * 35)),
                metrics={"loss": losses[-1]},
                checkpoint=checkpoint_record(state_path, "multimodal", completed_steps, steps),
                sample_predictions=predictions,
            )
    if not losses:
        raise RuntimeError("检查点已达到配置的最大训练步数，无需继续训练")
    status(config, "保存LoRA检查点", 92, metrics={"loss": losses[-1]})
    model.save_pretrained(str(adapter_dir), safe_serialization=True)
    processor.save_pretrained(str(adapter_dir))
    trainable = sum(parameter.numel() for parameter in model.parameters() if parameter.requires_grad)
    total = sum(parameter.numel() for parameter in model.parameters())
    artifacts = [{"name": path.name, "type": path.suffix.lstrip(".") or "file", "uri": str(path), "size": path.stat().st_size} for path in adapter_dir.iterdir() if path.is_file()]
    return {
        "metrics": {
            "loss": losses[-1], "loss_initial": losses[0], "loss_average": round(sum(losses) / len(losses), 6),
            "steps": steps, "dataset_samples": len(samples), "unique_samples_seen": len(seen_images),
            "trainable_parameters": trainable, "total_parameters": total,
            "trainable_percent": round(trainable / total * 100, 4), "base_model": model_id,
            "learning_rate": learning_rate, "lora_rank": int(config.get("lora_rank", 4)),
        },
        "artifacts": artifacts,
        "sample_predictions": predictions,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    result_path = Path(config["result_path"])
    try:
        result = yolo_train(config) if config["trainer"] == "yolo" else multimodal_train(config)
        write_json(result_path, result)
        final_status = read_json(Path(config["status_path"]))
        final_status.update({"status": "completed", "phase": "训练完成", "progress": 100, "metrics": result.get("metrics", {}), "sample_predictions": result.get("sample_predictions", [])})
        write_json(Path(config["status_path"]), final_status)
        print("[100%] 训练完成", flush=True)
        return 0
    except KeyboardInterrupt:
        stopped_status = read_json(Path(config["status_path"]))
        stopped_status.update({"status": "stopped", "phase": "用户停止"})
        write_json(Path(config["status_path"]), stopped_status)
        return 1
    except Exception as exc:
        error = "{}: {}".format(type(exc).__name__, exc)
        write_json(result_path, {"error": error, "traceback": traceback.format_exc()[-6000:]})
        failed_status = read_json(Path(config["status_path"]))
        failed_status.update({"status": "error", "phase": "训练失败", "error": error})
        write_json(Path(config["status_path"]), failed_status)
        print(traceback.format_exc(), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
