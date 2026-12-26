"""Allow-listed server-side model selection for the paid workbench."""
import os


def text_model() -> str:
    model = os.environ.get("WORKBENCH_TEXT_MODEL", "deepseek-v4-flash").strip()
    if model not in {"deepseek-v4-flash", "deepseek-v4.1-flash"}:
        raise ValueError("Invalid workbench text model")
    return model
