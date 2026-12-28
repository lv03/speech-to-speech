from dataclasses import dataclass
from typing import Optional

from speech_to_speech.arguments_classes._fields import option


@dataclass
class ParaformerSTTHandlerArguments:
    paraformer_stt_model_name: str = option(
        "paraformer-zh",
        "The pretrained model to use. Default is 'paraformer-zh'. Can be choose from https://github.com/modelscope/FunASR",
    )
    paraformer_stt_device: str = option(
        "cuda",
        "The device type on which the model will run: 'auto' (first available of CUDA, NPU, XPU, MPS, CPU), 'cuda', 'npu', 'xpu', 'mps', or 'cpu'. Default is 'cuda'.",
    )
    paraformer_stt_gen_hotword: Optional[str] = option(
        None,
        "Model-level hotwords (space-separated) to boost recognition of domain terms, e.g. '脐腐病 番茄 补钙'.",
    )
    paraformer_stt_gen_postprocess_hotwords: Optional[str] = option(
        None,
        'Text-level hotword correction as a JSON object {wrong: target}, e.g. \'{"皮酒病": "脐腐病"}\'. '
        "Space normalization for the SEACO output format is handled internally.",
    )
    paraformer_stt_gen_hotword_file: Optional[str] = option(
        None,
        "Path to a hotword file for model-level boosting. One term per line; "
        "'#' lines are comments. Terms are joined with spaces automatically.",
    )
    paraformer_stt_gen_postprocess_hotword_file: Optional[str] = option(
        None,
        "Path to a text-level hotword correction file. Each line is a bare target term "
        "(fuzzy) or an explicit mapping like '错词=>目标词'; '#' lines are comments.",
    )
