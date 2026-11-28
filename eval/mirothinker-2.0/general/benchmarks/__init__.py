"""Registry of the six General-capability benchmarks evaluated for MiroThinker-2.0 preview."""

from .aa_lcr import AaLcr
from .common import SampledBenchmark, fill, final_answer
from .gpqa_diamond import GpqaDiamond
from .ifbench import IFBench
from .math_arena import Aime2026, HmmtFeb2026, math_verify_match
from .mmlu_pro import MmluPro

BENCHMARKS: dict[str, type[SampledBenchmark]] = {
    "aime2026": Aime2026,
    "hmmt_feb2026": HmmtFeb2026,
    "gpqa_diamond": GpqaDiamond,
    "mmlu_pro": MmluPro,
    "ifbench": IFBench,
    "aa_lcr": AaLcr,
}

__all__ = [
    "BENCHMARKS",
    "AaLcr",
    "Aime2026",
    "GpqaDiamond",
    "HmmtFeb2026",
    "IFBench",
    "MmluPro",
    "SampledBenchmark",
    "fill",
    "final_answer",
    "math_verify_match",
]
