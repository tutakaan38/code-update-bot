"""Sürüm notlarını LLM ile okuyup değişiklikleri sınıflandırır.

Plan: Hafta 1, Çarşamba.
API diff'in göremediği BEHAVIOR (davranış) değişikliklerinin ana kaynağı burası.
"""

from ..models import Change


def analyze_changelog(package: str, old: str, new: str, text: str) -> list[Change]:
    """Changelog / migration rehberi metninden Change listesi çıkarır."""
    raise NotImplementedError("Hafta 1 Çarşamba: changelog analizi")
