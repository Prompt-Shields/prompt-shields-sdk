import { AnthropicCacheCreation } from '../types';

export type AnthropicStreamState = {
  containsChainOfThoughtMessage?: boolean;
  toolIndex?: number;
  /** PS fork (#73): the current content block is a server tool's */
  inServerToolBlock?: boolean;
  usage?: {
    input_tokens?: number;
    completion_tokens?: number;
    prompt_tokens_details?: {
      cached_tokens?: number;
    };
    cache_read_input_tokens?: number;
    cache_creation_input_tokens?: number;
    // PS fork (#9): cache writes by TTL, from message_start
    cache_creation?: AnthropicCacheCreation;
    // PS fork (#71): billing fields from message_start, for telemetry
    service_tier?: string;
    speed?: string;
  };
  model?: string;
  /** PS fork (#73): code points of text content streamed so far */
  textLength?: number;
  /**
   * PS fork (#73): the open text block: where it starts in the content and
   * its citations, sent as url_citation annotations when it closes
   */
  textBlock?: { start: number; citations: unknown[] };
};

// https://docs.anthropic.com/en/api/messages#response-stop-reason
export enum ANTHROPIC_STOP_REASON {
  max_tokens = 'max_tokens',
  stop_sequence = 'stop_sequence',
  tool_use = 'tool_use',
  end_turn = 'end_turn',
  pause_turn = 'pause_turn',
  refusal = 'refusal',
  model_context_window_exceeded = 'model_context_window_exceeded',
}

export interface AnthropicErrorObject {
  type: string;
  message: string;
}

export interface AnthropicErrorResponse {
  type: string;
  error: AnthropicErrorObject;
}
