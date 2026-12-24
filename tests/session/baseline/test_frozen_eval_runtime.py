"""Frozen replay switches restore classes without retaining each iteration."""

import pytest

from frozen_eval_runtime import frozen_switch
from siada.services.model_wrapper import ModelWrapper


def test_repeated_switches_keep_a_bounded_restoration_stack():
    original = ModelWrapper.__dict__["stream_response"]
    with pytest.MonkeyPatch.context() as patch:
        select, sources = frozen_switch(patch)
        restoration_count = len(patch._setattr)
        assert restoration_count > 0
        assert sources["commit"] == "7084b9c2410038561de0aecb4c6dd558b199f158"
        for _ in range(30):
            select(True)
            assert ModelWrapper.__dict__["stream_response"] is not original
            select(False)
            assert ModelWrapper.__dict__["stream_response"] is original
        assert len(patch._setattr) == restoration_count
        select(True)
    assert ModelWrapper.__dict__["stream_response"] is original


def test_frozen_switch_restores_classes_after_an_interrupted_replay():
    original = ModelWrapper.__dict__["stream_response"]
    with pytest.raises(RuntimeError, match="interrupted replay"):
        with pytest.MonkeyPatch.context() as patch:
            select, _ = frozen_switch(patch)
            select(True)
            raise RuntimeError("interrupted replay")
    assert ModelWrapper.__dict__["stream_response"] is original