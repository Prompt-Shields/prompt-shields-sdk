import { fileExtensionMimeTypeMap } from '../../globals';
import {
  Params,
  Message,
  ContentType,
  PromptCache,
  SYSTEM_MESSAGE_ROLES,
  ToolChoiceObject,
} from '../../types/requestBody';
import {
  AnthropicCacheCreation,
  ChatCompletionResponse,
  ErrorResponse,
  ProviderConfig,
} from '../types';
import {
  AnthropicErrorObject,
  AnthropicErrorResponse,
  AnthropicStreamState,
  ANTHROPIC_STOP_REASON,
} from './types';
import {
  generateInvalidProviderResponseError,
  transformFinishReason,
} from '../utils';
import { AnthropicErrorResponseTransform } from './utils';
import {
  anthropicChatAnnotations,
  chatAnnotations,
} from '../../adapters/chatCitations';
import {
  MAX_CITATIONS,
  anthropicBlockAnnotations,
  codePointLength,
} from '../../adapters/responses/webSearchOutput';
import {
  extendedBlockAnnotations,
  extendedChatAnnotations,
  CitationCall,
  citationCallOf,
  citationCallOfRequest,
  extendedRequest,
  historyCitedBlocks,
} from '../../adapters/citationsExtended';

// TODO: this configuration does not enforce the maximum token limit for the input parameter. If you want to enforce this, you might need to add a custom validation function or a max property to the ParameterConfig interface, and then use it in the input configuration. However, this might be complex because the token count is not a simple length check, but depends on the specific tokenization method used by the model.

interface AnthropicTool extends PromptCache {
  name: string;
  description?: string;
  input_schema?: {
    type: string;
    properties: Record<
      string,
      {
        type: string;
        description: string;
      }
    >;
    required: string[];
    $defs: Record<string, any>;
  };
  type?: string;
  display_width_px?: number;
  display_height_px?: number;
  display_number?: number;
  /**
   * When true, this tool is not loaded into context initially.
   * Claude discovers it via Tool Search Tool on-demand.
   */
  defer_loading?: boolean;
  /**
   * List of tool types that can call this tool programmatically.
   * E.g., ["code_execution_20250825"] enables Programmatic Tool Calling.
   */
  allowed_callers?: string[];
  /**
   * Example inputs demonstrating how to use this tool.
   */
  input_examples?: Record<string, any>[];
}

interface AnthropicToolResultContentItem {
  type: 'tool_result';
  tool_use_id: string;
  content?:
    | {
        type: string;
        text?: string;
        cache_control?: {
          type: string;
          ttl?: number;
        };
      }[]
    | string;
}

interface AnthropicBase64ImageContentItem {
  type: 'image';
  source: {
    type: 'base64';
    media_type: string;
    data: string;
  };
}

interface AnthropicUrlImageContentItem {
  type: 'image';
  source: {
    type: 'url';
    url: string;
  };
}

interface AnthropicTextContentItem {
  type: 'text';
  text: string;
}

interface AnthropicUrlPdfContentItem {
  type: string;
  source: {
    type: string;
    url: string;
  };
}

interface AnthropicBase64PdfContentItem {
  type: string;
  source: {
    type: string;
    data: string;
    media_type: string;
  };
}

interface AnthropicPlainTextContentItem {
  type: string;
  source: {
    type: string;
    data: string;
    media_type: string;
  };
}

type AnthropicMessageContentItem =
  | AnthropicToolResultContentItem
  | AnthropicBase64ImageContentItem
  | AnthropicUrlImageContentItem
  | AnthropicTextContentItem
  | AnthropicUrlPdfContentItem
  | AnthropicBase64PdfContentItem
  | AnthropicPlainTextContentItem;

interface AnthropicMessage extends Message, PromptCache {
  content: AnthropicMessageContentItem[];
}

const transformAssistantMessage = (
  msg: Message,
  citationCall?: CitationCall
): AnthropicMessage => {
  let transformedContent: AnthropicContentItem[] = [];
  let inputContent: ContentType[] | string | undefined =
    msg.content_blocks ?? msg.content;
  const containsToolCalls = msg.tool_calls && msg.tool_calls.length;
  // PS fork (#73, opt-in): annotations whose gateway-signed encrypted index
  // verifies go back as text block citations (adapters/citationsExtended.ts)
  const cited =
    citationCall && !msg.content_blocks
      ? historyCitedBlocks(inputContent, (msg as any).annotations, citationCall)
      : null;

  if (cited) {
    transformedContent.push(...(cited as AnthropicContentItem[]));
  } else if (inputContent && typeof inputContent === 'string') {
    transformedContent.push({
      type: 'text',
      text: inputContent,
    });
  } else if (
    inputContent &&
    typeof inputContent === 'object' &&
    inputContent.length
  ) {
    inputContent.forEach((item) => {
      if (item.type !== 'tool_use') {
        transformedContent.push(item as AnthropicContentItem);
      }
    });
  }
  if (containsToolCalls) {
    msg.tool_calls.forEach((toolCall: any) => {
      transformedContent.push({
        type: 'tool_use',
        name: toolCall.function.name,
        id: toolCall.id,
        input: toolCall.function.arguments?.length // we need to send an empty object if the arguments are not provided
          ? JSON.parse(toolCall.function.arguments)
          : {},
        ...(toolCall.cache_control && {
          cache_control: toolCall.cache_control,
        }),
      });
    });
  }
  return {
    role: msg.role,
    content: transformedContent as AnthropicMessageContentItem[],
  };
};

const transformToolMessage = (msg: Message): AnthropicMessage => {
  const tool_use_id = msg.tool_call_id ?? '';
  return {
    role: 'user',
    content: [
      {
        type: 'tool_result',
        tool_use_id,
        content: msg.content,
      },
    ],
  };
};

const transformAndAppendImageContentItem = (
  item: ContentType,
  transformedMessage: AnthropicMessage
) => {
  if (!item?.image_url?.url || typeof transformedMessage.content === 'string')
    return;
  const url = item.image_url.url;
  const isBase64EncodedImage = url.startsWith('data:');
  if (!isBase64EncodedImage) {
    transformedMessage.content.push({
      type: 'image',
      source: {
        type: 'url',
        url,
      },
    });
  } else {
    const parts = url.split(';');
    if (parts.length === 2) {
      const base64ImageParts = parts[1].split(',');
      const base64Image = base64ImageParts[1];
      const mediaTypeParts = parts[0].split(':');
      if (mediaTypeParts.length === 2 && base64Image) {
        const mediaType = mediaTypeParts[1];
        transformedMessage.content.push({
          type:
            mediaType === fileExtensionMimeTypeMap.pdf ? 'document' : 'image',
          source: {
            type: 'base64',
            media_type: mediaType,
            data: base64Image,
          },
          ...((item as any).cache_control && {
            cache_control: { type: 'ephemeral' },
          }),
        });
      }
    }
  }
};

const transformAndAppendFileContentItem = (
  item: ContentType,
  transformedMessage: AnthropicMessage,
  extendedCitations = false
) => {
  // PS fork (#73, opt-in): `citations: { enabled: true }` on a file part
  // asks for document citations (adapters/citationsExtended.ts)
  const citations =
    extendedCitations && (item as any).citations?.enabled === true
      ? { citations: { enabled: true } }
      : {};
  const mimeType =
    (item.file?.mime_type as keyof typeof fileExtensionMimeTypeMap) ||
    fileExtensionMimeTypeMap.pdf;
  if (item.file?.file_url) {
    transformedMessage.content.push({
      type: 'document',
      source: {
        type: 'url',
        url: item.file.file_url,
      },
      ...citations,
    });
  } else if (item.file?.file_data) {
    const contentType =
      mimeType === fileExtensionMimeTypeMap.txt ? 'text' : 'base64';
    transformedMessage.content.push({
      type: 'document',
      source: {
        type: contentType,
        data: item.file.file_data,
        media_type: mimeType,
      },
      ...citations,
    });
  }
};

/**
 * Build Anthropic's output_config from OpenAI-compatible params.
 * Merges response_format → output_config.format and reasoning_effort → output_config.effort.
 */
const buildAnthropicOutputConfig = (
  params: Params
): Record<string, any> | undefined => {
  const outputConfig: Record<string, any> = {};

  if (params.response_format?.type === 'json_schema') {
    outputConfig.format = {
      type: 'json_schema',
      schema:
        params.response_format.json_schema?.schema ??
        params.response_format.json_schema,
    };
  }

  if (params.reasoning_effort) {
    outputConfig.effort = params.reasoning_effort;
  }

  return Object.keys(outputConfig).length > 0 ? outputConfig : undefined;
};

export const AnthropicChatCompleteConfig: ProviderConfig = {
  model: {
    param: 'model',
    default: 'claude-sonnet-4-5',
    required: true,
  },
  messages: [
    {
      param: 'messages',
      required: true,
      transform: (params: Params, providerOptions?: unknown) => {
        // PS fork (#73): opt-in citation mappings
        const citationCall = citationCallOf(providerOptions);
        const extendedCitations = !!citationCall;
        let messages: AnthropicMessage[] = [];
        // Transform the chat messages into a simple prompt
        if (params.messages) {
          params.messages.forEach((msg: Message & PromptCache) => {
            if (SYSTEM_MESSAGE_ROLES.includes(msg.role)) return;

            if (msg.role === 'assistant') {
              messages.push(transformAssistantMessage(msg, citationCall));
            } else if (msg.role === 'tool') {
              // even though anthropic supports images in tool results, openai doesn't support it yet
              messages.push(transformToolMessage(msg));
            } else if (
              msg.content &&
              typeof msg.content === 'object' &&
              msg.content.length
            ) {
              const transformedMessage: AnthropicMessage = {
                role: msg.role,
                content: [],
              };
              msg.content.forEach((item) => {
                if (item.type === 'text') {
                  transformedMessage.content.push({
                    type: item.type,
                    text: item.text,
                    ...((item as any).cache_control && {
                      cache_control: { type: 'ephemeral' },
                    }),
                  });
                } else if (item.type === 'image_url') {
                  transformAndAppendImageContentItem(item, transformedMessage);
                } else if (item.type === 'file') {
                  transformAndAppendFileContentItem(
                    item,
                    transformedMessage,
                    extendedCitations
                  );
                }
              });
              messages.push(transformedMessage as AnthropicMessage);
            } else {
              messages.push({
                role: msg.role,
                content: msg.content as AnthropicMessageContentItem[],
              });
            }
          });
        }

        return messages;
      },
    },
    {
      param: 'system',
      required: false,
      transform: (params: Params) => {
        let systemMessages: AnthropicMessageContentItem[] = [];
        // Transform the chat messages into a simple prompt
        if (params.messages) {
          params.messages.forEach((msg: Message & PromptCache) => {
            if (
              SYSTEM_MESSAGE_ROLES.includes(msg.role) &&
              msg.content &&
              typeof msg.content === 'object' &&
              msg.content[0].text
            ) {
              msg.content.forEach((_msg) => {
                systemMessages.push({
                  text: _msg.text,
                  type: 'text',
                  ...((_msg as any)?.cache_control && {
                    cache_control: { type: 'ephemeral' },
                  }),
                });
              });
            } else if (
              SYSTEM_MESSAGE_ROLES.includes(msg.role) &&
              typeof msg.content === 'string'
            ) {
              systemMessages.push({
                ...(msg?.cache_control && {
                  cache_control: { type: 'ephemeral' },
                }),
                text: msg.content,
                type: 'text',
              });
            }
          });
        }
        return systemMessages;
      },
    },
  ],
  tools: {
    param: 'tools',
    required: false,
    transform: (params: Params) => {
      const tools: AnthropicTool[] = [];
      if (params.tools) {
        params.tools.forEach((tool) => {
          if (tool.function) {
            tools.push({
              name: tool.function.name,
              description: tool.function?.description || '',
              input_schema: {
                type: tool.function.parameters?.type || 'object',
                properties: tool.function.parameters?.properties || {},
                required: tool.function.parameters?.required || [],
                $defs: tool.function.parameters?.['$defs'] || {},
              },
              ...(tool.cache_control && {
                cache_control: { type: 'ephemeral' },
              }),
              // Advanced tool use properties (nested in function object per OpenAI format)
              ...(tool.function.defer_loading !== undefined && {
                defer_loading: tool.function.defer_loading,
              }),
              ...(tool.function.allowed_callers && {
                allowed_callers: tool.function.allowed_callers,
              }),
              ...(tool.function.input_examples && {
                input_examples: tool.function.input_examples,
              }),
              // PS fork: upstream 2.0.0 forwarded `strict` here; Portkey reverted
              // it in enterprise 2.4.4 (Anthropic accepts only a subset of JSON
              // Schema for tool inputs), so it is not forwarded.
            });
          } else if (tool.type) {
            // Handle special tool types (tool search tools, code_execution, mcp_toolset, etc.)
            const toolOptions = tool[tool.type];
            tools.push({
              ...(toolOptions && { ...toolOptions }),
              name: tool.type,
              type: toolOptions?.name,
              ...(tool.cache_control && {
                cache_control: { type: 'ephemeral' },
              }),
            });
          }
        });
      }
      return tools;
    },
  },
  tool_choice: {
    param: 'tool_choice',
    required: false,
    transform: (params: Params) => {
      if (params.tool_choice) {
        if (typeof params.tool_choice === 'string') {
          if (params.tool_choice === 'required') return { type: 'any' };
          else if (params.tool_choice === 'auto') return { type: 'auto' };
          else if (params.tool_choice === 'none') return { type: 'none' };
        } else if (typeof params.tool_choice === 'object') {
          return {
            type: 'tool',
            name: (params.tool_choice as ToolChoiceObject).function.name,
          };
        }
      }
      return null;
    },
  },
  max_tokens: {
    param: 'max_tokens',
    required: true,
    default: 64000,
  },
  max_completion_tokens: {
    param: 'max_tokens',
  },
  temperature: {
    param: 'temperature',
    default: 1,
    min: 0,
    max: 1,
  },
  top_p: {
    param: 'top_p',
    default: -1,
    min: -1,
  },
  top_k: {
    param: 'top_k',
    default: -1,
  },
  stop: {
    param: 'stop_sequences',
  },
  stream: {
    param: 'stream',
    default: false,
  },
  // anthropic specific fields
  user: {
    param: 'metadata.user_id',
  },
  thinking: {
    param: 'thinking',
    required: false,
  },
  // Build output_config from response_format and/or reasoning_effort.
  // Both map to the same Anthropic param, so we use a shared builder.
  // - response_format.json_schema → output_config.format
  // - reasoning_effort → output_config.effort
  // See: https://docs.anthropic.com/en/docs/build-with-claude/structured-outputs
  // See: https://platform.claude.com/docs/en/build-with-claude/effort
  response_format: {
    param: 'output_config',
    required: false,
    transform: (params: Params) => buildAnthropicOutputConfig(params),
  },
  reasoning_effort: [
    {
      param: 'output_config',
      required: false,
      transform: (params: Params) => buildAnthropicOutputConfig(params),
    },
    {
      param: 'thinking',
      required: false,
      transform: (params: Params) => {
        return { type: 'adaptive' };
      },
    },
  ],
};

interface AnthorpicTextContentItem {
  type: 'text';
  text: string;
}

interface AnthropicToolContentItem {
  type: 'tool_use';
  name: string;
  id: string;
  input: Record<string, any>;
}

type AnthropicContentItem = AnthorpicTextContentItem | AnthropicToolContentItem;

export interface AnthropicChatCompleteResponse {
  id: string;
  type: string;
  role: string;
  content: AnthropicContentItem[];
  stop_reason: ANTHROPIC_STOP_REASON;
  model: string;
  stop_sequence: null | string;
  usage: {
    input_tokens: number;
    output_tokens: number;
    cache_creation_input_tokens?: number;
    cache_read_input_tokens?: number;
    cache_creation?: AnthropicCacheCreation;
  } & AnthropicBillingUsage;
}

/**
 * PS fork (#71): usage fields that change what a call costs beyond its
 * token counts: server tool requests (web search is billed per request),
 * the service tier and fast mode (`speed`).
 */
export interface AnthropicBillingUsage {
  server_tool_use?: { web_search_requests?: number };
  service_tier?: string;
  speed?: string;
}

/**
 * PS fork (#71): the billing fields of an Anthropic `usage`, copied onto the
 * Chat Completions usage so gateway telemetry prices the call as the SDK
 * does (web search fees, fast mode). Absent fields are left out.
 */
export function anthropicBillingUsage(
  u: AnthropicBillingUsage | undefined
): AnthropicBillingUsage {
  const out: AnthropicBillingUsage = {};
  const searches = u?.server_tool_use?.web_search_requests;
  if (typeof searches === 'number' && searches > 0)
    out.server_tool_use = { web_search_requests: searches };
  if (typeof u?.service_tier === 'string') out.service_tier = u.service_tier;
  if (typeof u?.speed === 'string') out.speed = u.speed;
  return out;
}

export interface AnthropicChatCompleteStreamResponse {
  type: string;
  index: number;
  delta: {
    type?: string;
    text?: string;
    partial_json?: string;
    stop_reason?: ANTHROPIC_STOP_REASON;
  };
  content_block?: {
    type: string;
    id?: string;
    text?: string;
    name?: string;
    input?: {};
  };
  usage?: {
    output_tokens?: number;
    input_tokens?: number;
    cache_creation_input_tokens?: number;
    cache_read_input_tokens?: number;
    cache_creation?: AnthropicCacheCreation;
  } & AnthropicBillingUsage;
  message?: {
    model?: string;
    usage?: {
      output_tokens?: number;
      input_tokens?: number;
      cache_creation_input_tokens?: number;
      cache_read_input_tokens?: number;
      cache_creation?: AnthropicCacheCreation;
    } & AnthropicBillingUsage;
  };
  error?: AnthropicErrorObject;
}

export const getAnthropicChatCompleteResponseTransform = (provider: string) => {
  const AnthropicChatCompleteResponseTransform: (
    response: AnthropicChatCompleteResponse | AnthropicErrorResponse,
    responseStatus: number,
    responseHeaders: Headers,
    strictOpenAiCompliance: boolean,
    gatewayRequestUrl?: string,
    gatewayRequest?: Params
  ) => ChatCompletionResponse | ErrorResponse = (
    response,
    responseStatus,
    _responseHeaders,
    strictOpenAiCompliance,
    _gatewayRequestUrl,
    gatewayRequest
  ) => {
    if (responseStatus !== 200 && 'error' in response) {
      return AnthropicErrorResponseTransform(response, provider);
    }

    if ('content' in response) {
      const {
        input_tokens = 0,
        output_tokens = 0,
        cache_creation_input_tokens,
        cache_read_input_tokens,
        cache_creation,
      } = response?.usage ?? {};

      const shouldSendCacheUsage =
        cache_creation_input_tokens || cache_read_input_tokens;

      let content: string = '';
      response.content.forEach((item) => {
        if (item.type === 'text') {
          content += item.text;
        }
      });

      // PS fork (#73): web search citations as url_citation annotations
      // (opt-in: with encrypted indices and URL document citations)
      const annotations = extendedRequest(gatewayRequest)
        ? extendedChatAnnotations(response.content, gatewayRequest)
        : anthropicChatAnnotations(response.content);

      const toolCalls: any = [];
      response.content.forEach((item) => {
        if (item.type === 'tool_use') {
          toolCalls.push({
            id: item.id,
            type: 'function',
            function: {
              name: item.name,
              arguments: JSON.stringify(item.input),
            },
          });
        }
      });

      const promptTokens =
        input_tokens +
        (cache_read_input_tokens ?? 0) +
        (cache_creation_input_tokens ?? 0);
      const totalTokens = promptTokens + output_tokens;

      return {
        id: response.id,
        object: 'chat.completion',
        created: Math.floor(Date.now() / 1000),
        model: response.model,
        provider: provider,
        choices: [
          {
            message: {
              role: 'assistant',
              content,
              ...(!strictOpenAiCompliance && {
                content_blocks: response.content.filter(
                  (item) => item.type !== 'tool_use'
                ),
              }),
              tool_calls: toolCalls.length ? toolCalls : undefined,
              ...(annotations.length && { annotations }),
            },
            index: 0,
            logprobs: null,
            finish_reason: transformFinishReason(
              response.stop_reason,
              strictOpenAiCompliance
            ),
          },
        ],
        usage: {
          prompt_tokens: promptTokens,
          completion_tokens: output_tokens,
          total_tokens: totalTokens,
          prompt_tokens_details: {
            cached_tokens: cache_read_input_tokens ?? 0,
          },
          ...(shouldSendCacheUsage && {
            cache_read_input_tokens: cache_read_input_tokens,
            cache_creation_input_tokens: cache_creation_input_tokens,
            // PS fork (#9): 1-hour cache writes are priced separately
            ...(cache_creation_input_tokens && cache_creation
              ? { cache_creation }
              : {}),
          }),
          // PS fork (#71): web search requests, service tier, fast mode
          ...anthropicBillingUsage(response.usage),
        },
      };
    }

    return generateInvalidProviderResponseError(response, provider);
  };
  return AnthropicChatCompleteResponseTransform;
};

export const getAnthropicStreamChunkTransform = (
  provider: string,
  chunkPatternsToIgnore?: string[]
) => {
  const AnthropicChatCompleteStreamChunkTransform: (
    response: string,
    fallbackId: string,
    streamState: AnthropicStreamState,
    strictOpenAiCompliance: boolean,
    gatewayRequest?: Params
  ) => string | undefined = (
    responseChunk,
    fallbackId,
    streamState,
    strictOpenAiCompliance,
    gatewayRequest
  ) => {
    if (streamState.toolIndex == undefined) {
      streamState.toolIndex = -1;
    }
    let chunk = responseChunk.trim();
    // PS fork (#73): a text block's web search citations, as url_citation
    // annotations over its span of the content, when the block closes
    if (chunk.startsWith('event: content_block_stop')) {
      const block = streamState.textBlock;
      streamState.textBlock = undefined;
      const end = streamState.textLength ?? 0;
      const annotations = !block
        ? []
        : extendedRequest(gatewayRequest)
          ? // pseudonymised: the stream's offsets are the provider's text's
            citationCallOfRequest(gatewayRequest)?.pseudonymised
            ? []
            : extendedBlockAnnotations(
                block.citations,
                block.start,
                end,
                gatewayRequest
              )
          : chatAnnotations(
              anthropicBlockAnnotations(block.citations, block.start, end)
            );
      if (!annotations.length) return;
      return (
        `data: ${JSON.stringify({
          id: fallbackId,
          object: 'chat.completion.chunk',
          created: Math.floor(Date.now() / 1000),
          model: streamState.model,
          provider: provider,
          choices: [
            {
              delta: { annotations },
              index: 0,
              logprobs: null,
              finish_reason: null,
            },
          ],
        })}` + '\n\n'
      );
    }
    if (
      chunk.startsWith('event: ping') ||
      chunkPatternsToIgnore?.some((pattern) => chunk.startsWith(pattern))
    ) {
      return;
    }

    if (chunk.startsWith('event: message_stop')) {
      return 'data: [DONE]\n\n';
    }

    chunk = chunk.replace(/^event: content_block_delta[\r\n]*/, '');
    chunk = chunk.replace(/^event: content_block_start[\r\n]*/, '');
    chunk = chunk.replace(/^event: message_delta[\r\n]*/, '');
    chunk = chunk.replace(/^event: message_start[\r\n]*/, '');
    chunk = chunk.replace(/^event: error[\r\n]*/, '');
    chunk = chunk.replace(/^data: /, '');
    chunk = chunk.trim();

    const parsedChunk: AnthropicChatCompleteStreamResponse = JSON.parse(chunk);

    if (parsedChunk.type === 'error' && parsedChunk.error) {
      return (
        `data: ${JSON.stringify({
          id: fallbackId,
          object: 'chat.completion.chunk',
          created: Math.floor(Date.now() / 1000),
          model: '',
          provider: provider,
          choices: [
            {
              finish_reason: parsedChunk.error.type,
              delta: {
                content: '',
              },
            },
          ],
        })}` +
        '\n\n' +
        'data: [DONE]\n\n'
      );
    }

    if (parsedChunk.type === 'message_start' && parsedChunk.message?.usage) {
      streamState.model = parsedChunk?.message?.model ?? '';
      streamState.usage = {
        input_tokens: parsedChunk.message?.usage?.input_tokens,
        cache_read_input_tokens:
          parsedChunk.message?.usage?.cache_read_input_tokens,
        cache_creation_input_tokens:
          parsedChunk.message?.usage?.cache_creation_input_tokens,
        cache_creation: parsedChunk.message?.usage?.cache_creation,
        service_tier: parsedChunk.message?.usage?.service_tier,
        speed: parsedChunk.message?.usage?.speed,
      };
      return (
        `data: ${JSON.stringify({
          id: fallbackId,
          object: 'chat.completion.chunk',
          created: Math.floor(Date.now() / 1000),
          model: streamState.model,
          provider: provider,
          choices: [
            {
              delta: {
                content: '',
                role: 'assistant',
              },
              index: 0,
              logprobs: null,
              finish_reason: null,
            },
          ],
        })}` + '\n\n'
      );
    }

    // final chunk
    if (parsedChunk.type === 'message_delta' && parsedChunk.usage) {
      const {
        input_tokens = streamState.usage?.input_tokens ?? 0,
        output_tokens = 0,
        cache_creation_input_tokens = streamState.usage
          ?.cache_creation_input_tokens ?? 0,
        cache_read_input_tokens = streamState.usage?.cache_read_input_tokens ??
          0,
        cache_creation = streamState.usage?.cache_creation,
      } = parsedChunk.usage;
      const promptTokens =
        input_tokens +
        (cache_read_input_tokens ?? 0) +
        (cache_creation_input_tokens ?? 0);
      const totalTokens = promptTokens + output_tokens;
      const shouldSendCacheUsage =
        cache_read_input_tokens || cache_creation_input_tokens;
      return (
        `data: ${JSON.stringify({
          id: fallbackId,
          object: 'chat.completion.chunk',
          created: Math.floor(Date.now() / 1000),
          model: streamState.model,
          provider: provider,
          choices: [
            {
              index: 0,
              delta: {},
              finish_reason: transformFinishReason(
                parsedChunk.delta?.stop_reason,
                strictOpenAiCompliance
              ),
            },
          ],
          usage: {
            prompt_tokens: promptTokens,
            completion_tokens: output_tokens,
            total_tokens: totalTokens,
            prompt_tokens_details: {
              cached_tokens: cache_read_input_tokens ?? 0,
            },
            ...(shouldSendCacheUsage && {
              cache_read_input_tokens: cache_read_input_tokens,
              cache_creation_input_tokens: cache_creation_input_tokens,
              // PS fork (#9): 1-hour cache writes are priced separately
              ...(cache_creation_input_tokens && cache_creation
                ? { cache_creation }
                : {}),
            }),
            // PS fork (#71): web search requests (cumulative, from this
            // event), service tier and fast mode (from message_start)
            ...anthropicBillingUsage({
              service_tier: streamState.usage?.service_tier,
              speed: streamState.usage?.speed,
              ...parsedChunk.usage,
            }),
          },
        })}` + '\n\n'
      );
    }

    // PS fork (#73): text offsets and citations for the annotations above
    if (parsedChunk.type === 'content_block_start') {
      const cb: any = parsedChunk.content_block;
      if (cb?.type === 'text') {
        streamState.textBlock = {
          start: streamState.textLength ?? 0,
          citations: Array.isArray(cb.citations)
            ? cb.citations.slice(0, MAX_CITATIONS)
            : [],
        };
      } else {
        streamState.textBlock = undefined;
      }
    } else if (parsedChunk.type === 'content_block_delta') {
      const d: any = parsedChunk.delta;
      if (typeof d?.text === 'string') {
        streamState.textLength =
          (streamState.textLength ?? 0) + codePointLength(d.text);
      } else if (
        d?.type === 'citations_delta' &&
        d.citation &&
        streamState.textBlock &&
        streamState.textBlock.citations.length < MAX_CITATIONS
      ) {
        streamState.textBlock.citations.push(d.citation);
      }
    }

    const toolCalls = [];
    const isToolBlockStart: boolean =
      parsedChunk.type === 'content_block_start' &&
      parsedChunk.content_block?.type === 'tool_use';
    if (isToolBlockStart) {
      streamState.toolIndex = streamState.toolIndex + 1;
    }
    // PS fork (#73): server tool blocks (server_tool_use, e.g. web_search)
    // also stream input as partial_json; only a tool_use block's input is a
    // client tool call.
    if (parsedChunk.type === 'content_block_start') {
      streamState.inServerToolBlock =
        !isToolBlockStart &&
        parsedChunk.content_block?.type === 'server_tool_use';
    }
    const isToolBlockDelta: boolean =
      parsedChunk.type === 'content_block_delta' &&
      parsedChunk.delta?.partial_json != undefined &&
      !streamState.inServerToolBlock;

    if (isToolBlockStart && parsedChunk.content_block) {
      toolCalls.push({
        index: streamState.toolIndex,
        id: parsedChunk.content_block.id,
        type: 'function',
        function: {
          name: parsedChunk.content_block.name,
          arguments: '',
        },
      });
    } else if (isToolBlockDelta) {
      toolCalls.push({
        index: streamState.toolIndex,
        function: {
          arguments: parsedChunk.delta.partial_json,
        },
      });
    }

    const content = parsedChunk.delta?.text;

    const contentBlockObject = {
      index: parsedChunk.index,
      delta: parsedChunk.delta ?? parsedChunk.content_block ?? {},
    };
    delete contentBlockObject.delta.type;

    return (
      `data: ${JSON.stringify({
        id: fallbackId,
        object: 'chat.completion.chunk',
        created: Math.floor(Date.now() / 1000),
        model: streamState.model,
        provider: provider,
        choices: [
          {
            delta: {
              content,
              role: 'assistant',
              tool_calls: toolCalls.length ? toolCalls : undefined,
              ...(!strictOpenAiCompliance &&
                !toolCalls.length && {
                  content_blocks: [contentBlockObject],
                }),
            },
            index: 0,
            logprobs: null,
            finish_reason: null,
          },
        ],
      })}` + '\n\n'
    );
  };
  return AnthropicChatCompleteStreamChunkTransform;
};
