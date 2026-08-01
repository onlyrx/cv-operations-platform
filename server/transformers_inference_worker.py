import base64
import binascii
import json
import sys
from typing import Any, Dict

from .inference import InferenceExecutionError, InferenceExecutor


def main() -> int:
    try:
        payload: Dict[str, Any] = json.load(sys.stdin)
        image_bytes = base64.b64decode(str(payload.get("image_base64", "")), validate=True)
        model = payload.get("model") if isinstance(payload.get("model"), dict) else {}
        runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else {}
        parameters = payload.get("parameters") if isinstance(payload.get("parameters"), dict) else {}
        result = InferenceExecutor()._infer_transformers(
            model,
            runtime,
            image_bytes,
            str(payload.get("prompt", "")),
            parameters,
        )
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
        return 0
    except (InferenceExecutionError, ValueError, TypeError, binascii.Error, json.JSONDecodeError) as exc:
        sys.stderr.write(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
