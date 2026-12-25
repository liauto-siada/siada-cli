def admit_subtask(*, launch, **kwargs):
    """Stand in for first-turn admission in tool argument-routing tests."""
    launch.ready.set_result(None)
    return "Child result."