"""
Context Trimming Model Wrapper

A wrapper for any Model implementation that allows custom input processing/trimming
before passing to the underlying model. This wrapper is fully backward compatible
and transparent to the agents framework.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial
from time import perf_counter
from typing import Awaitable, Callable

from agents import Model, TResponseInputItem, ModelSettings, AgentOutputSchemaBase, Handoff, ModelTracing, \
    ModelResponse, ModelProvider
from agents.items import TResponseStreamEvent
from openai.types.responses.response_prompt_param import ResponsePromptParam

from siada.models.agent import Tool
from siada.models.model_base_config import is_claude_model
from siada.foundation.logging import logger
from siada.provider.retry import retry_model_call, retry_model_stream
from siada.provider.token_counting import TokenCountingInfo, provider_token_counting_info, with_input_processor
from siada.support.chat_compat_items import to_chat_compatible_items
from siada.foundation import eval_observer
from siada.services.response_timing import StreamResponseTiming


class ModelWrapper(Model):
    """
    A wrapper around any Model implementation that allows custom input processing.
    
    This wrapper intercepts calls to get_response() and stream_response() to apply
    custom input filtering/trimming logic before passing to the underlying model.
    
    Example:
        def my_input_processor(input_items):
            # Your custom logic here
            return input_items[-10:]  # Keep only last 10 items
        
        original_model = OpenAIChatCompletionsModel("gpt-4")
        wrapped_model = ContextTrimmingModel(original_model, my_input_processor)
        
        # Use in RunConfig
        run_config = RunConfig(model=wrapped_model)
    """
    
    def __init__(
        self,
        wrapped_model: Model,
        input_processor: Callable[[list[TResponseInputItem]], list[TResponseInputItem]] | None = None,
        *,
        before_request: Callable[[list[TResponseInputItem]], Awaitable[None]] | None = None,
        verify_model: Callable[[Model], None] | None = None,
        response_timing: Callable[[str | None, int | None, float | None, float | None], None] | None = None,
    ):
        """
        Initialize the context trimming model wrapper.
        
        Args:
            wrapped_model: The underlying Model implementation to wrap
            input_processor: Optional function to process/trim input items.
                           If None, input will be passed through unchanged.
                           Function signature: (input_items: list[TResponseInputItem]) -> list[TResponseInputItem]
            before_request: Optional async admission boundary before provider normalization.
                            Unlike input_processor, its failures abort the request.
            verify_model: Verify actual counting semantics before admission and normalization.
            response_timing: Observe completed output counts, request duration and time to first output.
        """
        self.wrapped_model = wrapped_model
        self.input_processor = input_processor
        self.before_request = before_request
        self.verify_model = verify_model
        self.response_timing = response_timing
        self.supports_native_responses_items = getattr(wrapped_model, "supports_native_responses_items", False)
        self.request_protocol = getattr(wrapped_model, "request_protocol", None)
        
        # Store metadata about the wrapped model for debugging
        self._wrapped_model_type = type(wrapped_model).__name__
        self._wrapped_model_str = str(wrapped_model)
    
    @staticmethod
    def _filter_malformed_reasoning_items(
        items: list[TResponseInputItem],
    ) -> list[TResponseInputItem]:
        """
        Filter out malformed reasoning items that are missing the `encrypted_content` field.
        
        Some models (e.g. Claude) may return reasoning items without the required
        `encrypted_content` field, which will cause errors when sent back to the API.
        This method removes such malformed items to prevent downstream failures.
        
        Args:
            items: The list of input items to filter
            
        Returns:
            Filtered list with malformed reasoning items removed
        """
        filtered: list[TResponseInputItem] = []
        for item in items:
            if isinstance(item, dict) and item.get("type") == "reasoning":
                if "encrypted_content" not in item or not item["encrypted_content"]:
                    # Skip reasoning items missing encrypted_content
                    continue
            filtered.append(item)
        return filtered

    def _process_input(
        self, 
        input: str | list[TResponseInputItem]
    ) -> str | list[TResponseInputItem]:
        """
        Process the input using the configured input_processor.
        
        This method first sanitizes the input by filtering out malformed items
        (e.g. reasoning items without encrypted_content) and by rewriting
        Responses-only apply_patch items into chat-completions proxies for
        non-Responses models, then applies the configured input_processor if
        present.
        
        Args:
            input: The original input (string or list of items)
            
        Returns:
            Processed input (same type as input)
        """
        # Only process list inputs, pass string inputs through unchanged
        if not isinstance(input, list):
            return input

        # Filter out malformed reasoning items for Claude models only
        sanitized = input
        model_name = getattr(self.wrapped_model, "model", None)
        if model_name and is_claude_model(model_name):
            sanitized = self._filter_malformed_reasoning_items(input)

        # Native Responses apply_patch items cannot cross a ChatCompletions
        # wire format: its converter raises ``UserError("Unhandled item type
        # or structure")`` as soon as replayed history contains
        # ``apply_patch_call`` / ``apply_patch_call_output``.  Rewrite them
        # into lossless function-call-shaped proxies whenever the wrapped
        # model does not speak the native Responses protocol; native models
        # (``ResponsesModel``) opt out via ``supports_native_responses_items``
        # and stay byte-for-byte identical.  This is a built-in step (not the
        # configurable ``input_processor``) on purpose: a raising processor is
        # swallowed below, which would let the raw items explode later, deep
        # inside the SDK conversion.
        if not getattr(self.wrapped_model, "supports_native_responses_items", False):
            sanitized = to_chat_compatible_items(sanitized)

        # If no processor is configured, return sanitized input
        if self.input_processor is None:
            return sanitized
        
        try:
            processed = self.input_processor(sanitized)
            # Ensure the processor returns a list
            if not isinstance(processed, list):
                raise ValueError(f"Input processor must return a list, got {type(processed)}")
            return processed
        except Exception as e:
            # Log the error but don't break the flow - fall back to sanitized input
            logger.warning(f"Input processor failed with error: {e}. Falling back to sanitized input.")
            return sanitized
    
    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> ModelResponse:
        """
        Get a response from the wrapped model with input processing.
        
        This method processes the input using the configured input_processor
        before passing it to the underlying model.
        """
        # Process the input
        if self.verify_model is not None:
            self.verify_model(self.wrapped_model)
        if self.before_request is not None:
            await self.before_request(input)
        processed_input = self._process_input(input)
        if not isinstance(self.wrapped_model, ModelWrapper) and isinstance(tracing, ModelTracing) and tracing.include_data():
            eval_observer.notify(
                "model_input", system_instructions=system_instructions,
                input=processed_input, model_settings=model_settings,
                tools=tools, model=self.wrapped_model,
            )
        
        # Call the wrapped model with processed input
        call = self.wrapped_model.get_response
        # Admission can wrap an already filtered model. Only the innermost
        # wrapper owns transport retries, keeping hooks and the budget single.
        if not isinstance(self.wrapped_model, ModelWrapper):
            call = partial(
                retry_model_call, call,
                model_name=getattr(self.wrapped_model, "raw_model_name", None)
                or getattr(self.wrapped_model, "model", None),
            )
        request_args = dict(
            system_instructions=system_instructions,
            input=processed_input,
            model_settings=model_settings,
            tools=tools,
            output_schema=output_schema,
            handoffs=handoffs,
            tracing=tracing,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt,
        )
        try:
            if isinstance(self.wrapped_model, ModelWrapper):
                return await call(**request_args)
            from siada.services.garbled_output import (
                GarbledModelOutputError, is_garbled_output,
                log_corrupt_response, needs_garbled_output_check, recovery_instructions,
                wait_before_corruption_retry,
            )
            if not needs_garbled_output_check(self.wrapped_model):
                return await call(**request_args)
            for attempt in range(3):
                response = await call(**request_args)
                if not await is_garbled_output(response.output):
                    return response
                log_corrupt_response(response.output, response.response_id, attempt + 1)
                if attempt == 2:
                    raise GarbledModelOutputError(
                        "lpai-glm-5.3 returned corrupt text after 2 retries "
                        f"(response_id={response.response_id}). Please retry or switch models."
                    )
                request_args["system_instructions"] = recovery_instructions(system_instructions)
                await wait_before_corruption_retry(attempt + 1)
            raise AssertionError("Unreachable text integrity retry state")
        except BaseException as error:
            if not isinstance(self.wrapped_model, ModelWrapper) and isinstance(tracing, ModelTracing) and tracing.include_data():
                eval_observer.notify("model_error", error=error)
            raise
    
    def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> AsyncIterator[TResponseStreamEvent]:
        """
        Stream a response from the wrapped model with input processing.
        
        This method processes the input using the configured input_processor
        before passing it to the underlying model.
        """
        async def admitted_stream():
            if self.verify_model is not None:
                self.verify_model(self.wrapped_model)
            if self.before_request is not None:
                await self.before_request(input)
            processed_input = self._process_input(input)
            if not isinstance(self.wrapped_model, ModelWrapper) and isinstance(tracing, ModelTracing) and tracing.include_data():
                eval_observer.notify(
                    "model_input", system_instructions=system_instructions,
                    input=processed_input, model_settings=model_settings,
                    tools=tools, model=self.wrapped_model,
                )

            def create_stream(instructions=system_instructions):
                return self.wrapped_model.stream_response(
                    system_instructions=instructions,
                    input=processed_input,
                    model_settings=model_settings,
                    tools=tools,
                    output_schema=output_schema,
                    handoffs=handoffs,
                    tracing=tracing,
                    previous_response_id=previous_response_id,
                    conversation_id=conversation_id,
                    prompt=prompt,
                )

            def transport_stream(instructions=system_instructions):
                return retry_model_stream(
                    lambda: create_stream(instructions),
                    model_name=getattr(self.wrapped_model, "raw_model_name", None)
                    or getattr(self.wrapped_model, "model", None),
                )

            from siada.services.garbled_output import checked_stream, needs_garbled_output_check
            # Exclude admission, compaction and input processing from model latency.
            # The observer belongs to this request, not the reusable model wrapper.
            timing = (
                StreamResponseTiming(self.response_timing, clock=perf_counter)
                if self.response_timing is not None else None
            )
            if isinstance(self.wrapped_model, ModelWrapper):
                stream = create_stream()
            elif needs_garbled_output_check(self.wrapped_model):
                stream = checked_stream(transport_stream, system_instructions)
            else:
                stream = transport_stream()
            try:
                async for event in stream:
                    if timing is not None:
                        timing.observe(event)
                    yield event
            except BaseException as error:
                if not isinstance(self.wrapped_model, ModelWrapper) and isinstance(tracing, ModelTracing) and tracing.include_data():
                    eval_observer.notify("model_error", error=error)
                raise
            finally:
                await stream.aclose()

        return admitted_stream()
    
    def __str__(self) -> str:
        """String representation for debugging."""
        return f"ContextTrimmingModel(wrapped={self._wrapped_model_type})"
    
    def __repr__(self) -> str:
        """Detailed representation for debugging."""
        processor_info = "with processor" if self.input_processor else "no processor"
        return f"ContextTrimmingModel(wrapped={self._wrapped_model_str}, {processor_info})"


class ModelProviderWrapper(ModelProvider):
    """
    A ModelProvider wrapper that automatically applies context trimming to all models.

    This provider wraps any underlying ModelProvider and automatically applies
    the same input processing logic to all models it provides.

    Example:
        def my_input_processor(input_items):
            return input_items[-10:]  # Keep only last 10 items

        base_provider = MultiProvider()
        trimming_provider = ContextTrimmingModelProvider(base_provider, my_input_processor)

        # Use in RunConfig - all models will be automatically wrapped
        run_config = RunConfig(model_provider=trimming_provider)
    """

    def __init__(
            self,
            base_provider: ModelProvider,
            input_processor: Callable[[list[TResponseInputItem]], list[TResponseInputItem]] | None = None,
            *,
            before_request: Callable[[list[TResponseInputItem]], Awaitable[None]] | None = None,
            on_model_resolved: Callable[[Model], None] | None = None,
            verify_model: Callable[[Model], None] | None = None,
            response_timing: Callable[[str | None, int | None, float | None, float | None], None] | None = None,
    ):
        """
        Initialize the context trimming model provider.

        Args:
            base_provider: The underlying ModelProvider to wrap
            input_processor: Optional function to process/trim input items for all models.
                           If None, models will be returned without wrapping.
            before_request: Optional async admission boundary before provider normalization.
            on_model_resolved: Observe the base model before wrapping or returning it.
                               Callback failures propagate rather than returning an untracked model.
            verify_model: Verify each request's actual model before admission and normalization.
            response_timing: Observe completed responses without caching request state on models.
        """
        self.base_provider = base_provider
        self.input_processor = input_processor
        self.before_request = before_request
        self.on_model_resolved = on_model_resolved
        self.verify_model = verify_model
        self.response_timing = response_timing

    def get_token_counting_info(self, model_name: str | None) -> TokenCountingInfo:
        """Forward counting metadata without resolving or caching a model."""
        return with_input_processor(provider_token_counting_info(self.base_provider, model_name), self.input_processor)

    def get_model(self, model_name: str | None) -> Model:
        """
        Get a model from the base provider and wrap it with context trimming.

        Args:
            model_name: The name of the model to get

        Returns:
            A ContextTrimmingModel wrapping the requested model
        """
        # Get the base model
        # Provider-owned HTTP clients may be reused; model instances are not cached.
        base_model = self.base_provider.get_model(model_name)
        if self.on_model_resolved is not None:
            self.on_model_resolved(base_model)
        # If no processor is configured, return the base model unchanged
        if self.input_processor is None and self.before_request is None and self.verify_model is None and self.response_timing is None:
            return base_model

        # Wrap with context trimming
        return ModelWrapper(
            base_model, self.input_processor, before_request=self.before_request, verify_model=self.verify_model,
            response_timing=self.response_timing,
        )

    def __str__(self) -> str:
        """String representation for debugging."""
        return f"ContextTrimmingModelProvider(base={type(self.base_provider).__name__})"

    def __repr__(self) -> str:
        """Detailed representation for debugging."""
        processor_info = "with processor" if self.input_processor else "no processor"
        return f"ContextTrimmingModelProvider(base={self.base_provider}, {processor_info})"

