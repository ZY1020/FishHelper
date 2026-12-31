"""CPU-only dense embeddings for the local FP32 BGE-M3 checkpoint on Windows."""

import mmap
import warnings
from pathlib import Path

import torch
from transformers import AutoConfig, AutoTokenizer, XLMRobertaModel


def _mapped_state(path: Path):
    # A normal private mapping reserves Windows commit for all 2.27 GB. Read
    # metadata only, then give the inference model read-only views of the file.
    metadata = torch.load(path, map_location="meta", weights_only=True)
    with path.open("rb") as source:
        mapping = mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ)
    tensors = {}
    with warnings.catch_warnings():
        # frombuffer keeps the mapping alive. Never train or modify these weights.
        warnings.filterwarnings("ignore", message="The given buffer is not writable", category=UserWarning)
        for name, tensor in metadata.items():
            offset = getattr(tensor.untyped_storage(), "_checkpoint_offset", None)
            if (offset is None or tensor.dtype != torch.float32 or not tensor.is_contiguous()
                    or tensor.storage_offset() != 0):
                raise ValueError("当前 PyTorch 或权重格式不支持按需读取 BGE-M3")
            tensors[name] = torch.frombuffer(
                mapping, offset=offset, count=tensor.numel(), dtype=tensor.dtype,
            ).view(tensor.shape)
    return tensors


class MappedBGE:
    def __init__(self, directory: str):
        root = Path(directory)
        config = AutoConfig.from_pretrained(root, local_files_only=True)
        if config.model_type != "xlm-roberta" or config.hidden_size != 1024:
            raise ValueError("本地目录中的模型与 BGE-M3 不符")
        model, info = XLMRobertaModel.from_pretrained(
            None, config=config, state_dict=_mapped_state(root / "pytorch_model.bin"),
            local_files_only=True, output_loading_info=True,
        )
        if any(info.values()):
            raise ValueError("BGE-M3 权重不完整或与模型结构不匹配")
        self.model = model.eval().requires_grad_(False)
        self.tokenizer = AutoTokenizer.from_pretrained(root, local_files_only=True)

    @torch.inference_mode()
    def encode(self, texts: list[str]):
        # BGE-M3 dense retrieval uses the normalized CLS token. Keep one listing
        # in flight so a long description does not pad all the other inputs.
        vectors = []
        for text in texts:
            inputs = self.tokenizer(text, truncation=True, max_length=8192, return_tensors="pt")
            cls = self.model(**inputs).last_hidden_state[0, 0]
            vectors.append(torch.nn.functional.normalize(cls, dim=0))
        return vectors
