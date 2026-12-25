"""Optional internal decision provider entry point."""

try:
    from siada.internal.provider.decision.li_provider import LiDecisionProvider
except ModuleNotFoundError as exc:
    if not exc.name or not (
        exc.name == "siada.internal" or exc.name.startswith("siada.internal.")
    ):
        raise