/**
 * Messages API Adapter
 *
 * Enables any provider to accept Anthropic Messages API format by transforming
 * to/from Chat Completions as an intermediate format.
 *
 * Native providers (anthropic, bedrock) bypass the adapter.
 */
import {
  ANTHROPIC,
  AZURE_AI_INFERENCE,
  BEDROCK,
  BEDROCK_MANTLE,
  CLAUDE_PLATFORM_AWS,
  GOOGLE_VERTEX_AI,
  META_MODEL_API,
} from '../../globals';

// Providers that natively support the Messages API
const PROVIDERS_THAT_HANDLE_MESSAGES_FOR_ALL_MODELS = new Set([
  ANTHROPIC,
  BEDROCK,
  // Claude Platform on AWS serves the first-party Messages API (#74).
  CLAUDE_PLATFORM_AWS,
  // The Meta Model API serves an Anthropic-compatible Messages API (#74).
  META_MODEL_API,
]);

const PROVIDERS_THAT_HANDLE_MESSAGES_FOR_ANTHROPIC_MODELS = new Set([
  GOOGLE_VERTEX_AI,
  AZURE_AI_INFERENCE,
  // Bedrock Mantle serves the Anthropic Messages API for Claude models (#74).
  BEDROCK_MANTLE,
]);

/**
 * Check if a provider natively supports the Messages API
 */
export function supportsMessagesApiNatively(
  provider: string,
  model: string
): boolean {
  return (
    (PROVIDERS_THAT_HANDLE_MESSAGES_FOR_ANTHROPIC_MODELS.has(
      provider.toLowerCase()
    ) &&
      model.includes('claude')) ||
    PROVIDERS_THAT_HANDLE_MESSAGES_FOR_ALL_MODELS.has(provider.toLowerCase())
  );
}

export {
  transformMessagesToChatCompletions,
  MessagesAdapterRequestError,
} from './requestTransform';
export { transformChatCompletionsToMessages } from './responseTransform';
export { transformStreamChunk, createStreamState } from './streamTransform';
