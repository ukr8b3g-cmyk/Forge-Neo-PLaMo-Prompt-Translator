"""On-demand inference with the official PLaMo 3 Translate 0.8B BF16 model."""

import asyncio
from contextlib import contextmanager, nullcontext
import gc
import hashlib
from importlib import metadata, util
import logging
import os
from pathlib import Path
import re
import shlex
import sys
from tempfile import TemporaryDirectory
import time

from packaging.version import InvalidVersion, Version

MODEL = "plamo-3-translate-0.8b"
REPOSITORY = "pfnet/" + MODEL
REVISION = "c5a33c561bc6a4fbac38c3460bbb384e15c0b231"
MIN_TRANSFORMERS = "4.56.0"
# Match the reviewed PFN code used by the ComfyUI edition.
CODE_HASHES = {
    "modeling_plamo.py": "498ff5f52b565315325ffff29b6c5e628a55156a4df5cd2bacb48a9c8697f32b",
    "tokenization_plamo.py": "68b769d516541603857ce9d2813e48193efe41abb64c1091311b973d491724d9",
}
FILES = (*CODE_HASHES, "model.safetensors", "config.json", "generation_config.json",
         "chat_template.jinja", "tokenizer_config.json", "tokenizer.jsonl", "special_tokens_map.json")
logger = logging.getLogger(__name__)


def requirements():
    missing = [name for name in ("torch", "accelerate", "numba", "huggingface_hub")
               if util.find_spec(name) is None]
    try:
        installed = getattr(sys.modules.get("transformers"), "__version__", None) or metadata.version("transformers")
        supported = Version(installed) >= Version(MIN_TRANSFORMERS)
    except (metadata.PackageNotFoundError, InvalidVersion):
        supported = False
    if not supported:
        missing.append(f"transformers>={MIN_TRANSFORMERS}")
    return missing


def install_command(packages):
    args = [sys.executable]
    if sys.flags.no_user_site:
        args.append("-s")
    args.extend(["-m", "pip", "install", *packages])
    if os.name != "nt":
        return shlex.join(args)
    # A PowerShell launcher works when pasted into either Windows terminal.
    def literal(arg):
        quoted = re.sub(r"[%!$`‘’‚‛“”„‟]", lambda m: f"' + [char]{ord(m[0])} + '", arg.replace("'", "''"))
        value = "'" + quoted + "'"
        return "(" + value + ")" if "[char]" in quoted else value

    return 'powershell.exe -NoProfile -Command "& ' + " ".join(map(literal, args)) + '"'


def complete_model(path):
    return all((path / name).is_file() for name in FILES)


class LocalModel:
    def __init__(self, backend):
        self.backend = backend
        self.loaded = None
        self.stage = None

    def path(self, config):
        from modules.paths_internal import models_path

        override = config["local_path"]
        return Path(override).expanduser() if override else Path(models_path) / "LLM" / MODEL

    def status(self, config):
        path = self.path(config)
        missing = requirements()
        loaded = self.loaded is not None and self.loaded[:2] == (path, config["local_device"])
        available = complete_model(path)
        if self.stage:
            status = self.stage
        elif missing:
            status = "localDeps"
        elif loaded:
            status = "ready"
        elif available:
            status = "notLoaded"
        elif config["local_path"] or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
            status = "localIncomplete"
        else:
            status = "localMissing"
        return {"status": status, "path": str(path), "loaded": loaded, "available": available,
                "install_command": install_command(missing) if missing else ""}

    def download(self, path):
        from huggingface_hub import snapshot_download

        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and (not path.is_dir() or any(path.iterdir())):
            if complete_model(path):
                return
            raise self.backend.TranslationError("localIncomplete")
        self.stage = "localDownloading"
        try:
            with TemporaryDirectory(dir=path.parent, prefix=".plamo-") as temp:
                staged = Path(temp) / MODEL
                snapshot_download(REPOSITORY, revision=REVISION, local_dir=staged,
                                  allow_patterns=[*FILES, "LICENSE/*", "README.md"])
                if not complete_model(staged):
                    raise self.backend.TranslationError("localIncomplete")
                try:
                    if path.is_dir() and not any(path.iterdir()):
                        path.rmdir()
                    staged.rename(path)
                except OSError:
                    if not complete_model(path):
                        raise
        except self.backend.TranslationError:
            raise
        except Exception as exc:
            logger.exception("Could not download the official PLaMo model")
            raise self.backend.TranslationError("localDownloadFailed") from exc

    def unload(self):
        if self.loaded is None:
            return False
        self.loaded = None
        gc.collect()
        return True

    def load(self, path, choice, dtype):
        from transformers.dynamic_module_utils import get_class_from_dynamic_module

        key = (path, choice)
        if self.loaded is not None and self.loaded[:2] == key:
            return self.loaded[2:]
        for name, digest in CODE_HASHES.items():
            if hashlib.sha256((path / name).read_bytes()).hexdigest() != digest:
                raise self.backend.TranslationError("localModelCode")
        self.unload()
        tokenizer_class = get_class_from_dynamic_module("tokenization_plamo.Plamo3Tokenizer", path, local_files_only=True)
        model_class = get_class_from_dynamic_module("modeling_plamo.Plamo3ForCausalLM", path, local_files_only=True)
        config_class = get_class_from_dynamic_module("modeling_plamo.Plamo3Config", path, local_files_only=True)
        tokenizer = tokenizer_class.from_pretrained(path, local_files_only=True)
        model = model_class.from_pretrained(
            path, config=config_class.from_pretrained(path, local_files_only=True),
            dtype=dtype, local_files_only=True, use_safetensors=True,
        ).eval()
        self.loaded = (*key, tokenizer, model)
        return tokenizer, model

    def translate(self, config, source, target, source_lang):
        if requirements():
            raise self.backend.TranslationError("localDeps")
        try:
            path = self.path(config)
            if not complete_model(path):
                if config["local_path"]:
                    raise self.backend.TranslationError("localIncomplete")
                self.download(path)
            return self.infer(path, config, source, target, source_lang)
        except self.backend.TranslationError:
            raise
        except Exception as exc:
            logger.exception("Local PLaMo translation failed")
            raise self.backend.TranslationError("localFailed") from exc
        finally:
            self.stage = None

    def infer(self, path, config, source, target, source_lang):
        import torch

        choice = config["local_device"]
        device = torch.device("cpu")
        guard = nullcontext()
        deadline = time.monotonic() + config["timeout"]
        if choice == "gpu":
            from modules import devices

            device = torch.device(devices.get_optimal_device())
            if device.type != "cuda" or not torch.cuda.is_available():
                raise self.backend.TranslationError("localNoGpu")
            guard = self.gpu_queue(deadline)

        with guard, torch.inference_mode():
            if time.monotonic() >= deadline:
                raise self.backend.TranslationError("deadline")
            dtype = torch.float32
            if device.type == "cuda":
                with torch.cuda.device(device):
                    if torch.cuda.is_bf16_supported():
                        dtype = torch.bfloat16
            self.stage = "loadingModel"
            tokenizer, model = self.load(path, choice, dtype)
            try:
                if device.type == "cuda":
                    model.to(device)
                self.stage = "localTranslating"
                text, complete = asyncio.run(self.translate_text(
                    tokenizer, model, source, target, source_lang, config["max_tokens"], deadline,
                ))
                return {"status": "translated" if complete else "partial", "text": text}
            except torch.cuda.OutOfMemoryError as exc:
                raise self.backend.TranslationError("localMemory") from exc
            finally:
                if device.type == "cuda":
                    # Forge's image models can use the VRAM as soon as the queue lock is released.
                    try:
                        model.to("cpu")
                    except Exception:
                        self.loaded = None
                        raise
                    finally:
                        torch.cuda.empty_cache()

    @contextmanager
    def gpu_queue(self, deadline):
        from modules.call_queue import queue_lock

        self.stage = "localWaiting"
        while not queue_lock.acquire(False):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self.backend.TranslationError("deadline")
            time.sleep(min(0.1, remaining))
        try:
            yield
        finally:
            queue_lock.release()

    async def translate_text(self, tokenizer, model, source, target, source_lang, limit, deadline):
        async def complete(piece):
            input_language = "" if source_lang == "auto" else f"<|plamo:key|>lang<|plamo:val|>{source_lang}"
            prompt = ("<|plamo:tag|>dataset<|plamo:msg|>translation"
                      f"<|plamo:tag|>input{input_language}<|plamo:msg|>{piece}"
                      f"<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>{target}<|plamo:msg|>")
            encoded = tokenizer(prompt, return_tensors="pt").to(model.device)
            length = encoded.input_ids.shape[1]
            context = getattr(model.config, "max_position_embeddings", None)
            if type(context) is int and length + limit > context:
                raise self.backend.TranslationError("context")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self.backend.TranslationError("deadline")
            output = model.generate(**encoded, do_sample=False, max_new_tokens=limit, max_time=remaining)
            if time.monotonic() >= deadline:
                raise self.backend.TranslationError("deadline")
            ids = output[0, length:].tolist()
            eos = model.generation_config.eos_token_id
            eos = eos if isinstance(eos, list) else [eos]
            text = tokenizer.decode(ids, skip_special_tokens=True)
            if not text.strip() or self.backend.CONTROL_TOKEN.search(text):
                raise self.backend.TranslationError("response")
            self.backend.validate_output(text)
            return text, bool(ids) and ids[-1] in eos

        return await self.backend.translate_segments(source, complete)
