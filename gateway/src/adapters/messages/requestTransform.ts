/**
 * Anthropic Messages API → Chat Completions Request Transform
 *
 * Converts Anthropic Messages API requests to Chat Completions format.
 * This allows any provider to accept requests in Anthropic's format.
 */

import { Params, Message, ContentType } from '../../types/requestBody';
import { AZURE_OPEN_AI, OPEN_AI } from '../../globals';

/**
 * PS fork (#73): a Messages request the Chat Completions adapter cannot
 * translate faithfully (e.g. `tool_choice` naming a server tool). Answered
 * with a 400 in Anthropic's error shape before any upstream call.
 */
export class MessagesAdapterRequestError extends Error {}

/**
 * PS fork (#73): providers whose Chat Completions API takes PDFs as `file`
 * parts (`file_data` is a data URL). Every other provider gets the gateway's
 * convention, an `image_url` part with the document's data URL or URL,
 * which the Gemini, Vertex AI and Bedrock transforms read as a document.
 */
const FILE_PART_PROVIDERS = new Set([OPEN_AI, AZURE_OPEN_AI]);

/**
 * Transform Anthropic Messages API request to Chat Completions format.
 * `provider` (the target) picks how documents are sent; see
 * FILE_PART_PROVIDERS.
 */
export function transformMessagesToChatCompletions(
  req: any,
  provider?: string
): Params {
  const messages: Message[] = [];
  const ctx: TransformContext = {
    fileParts: !!provider && FILE_PART_PROVIDERS.has(provider.toLowerCase()),
  };

  // Transform system message
  if (req.system) {
    const systemContent =
      typeof req.system === 'string'
        ? req.system
        : req.system.map((block: any) => block.text).join('\n');
    messages.push({ role: 'system', content: systemContent });
  }

  // Transform messages
  for (const msg of req.messages || []) {
    const transformed = transformMessage(msg, ctx);
    if (transformed) {
      if (Array.isArray(transformed)) {
        messages.push(...transformed);
      } else {
        messages.push(transformed);
      }
    }
  }

  // Build result
  const result: Params = {
    model: req.model,
    messages,
    max_completion_tokens: req.max_tokens,
  };

  // Map common parameters
  if (req.temperature != null) result.temperature = req.temperature;
  if (req.top_p != null) result.top_p = req.top_p;
  if (req.stream != null) result.stream = req.stream;
  if (req.stop_sequences) result.stop = req.stop_sequences;

  if (result.stream) {
    result.stream_options = {
      include_usage: true,
    };
  }

  // Transform tools. PS fork (#73): only custom (client) tools become
  // functions. Server tools (`web_search_*`, `web_fetch_*`, code execution)
  // and Anthropic-defined client tools (`bash_*`, `text_editor_*`,
  // `computer_*`) have no input_schema and no Chat Completions equivalent;
  // sent as parameterless functions, the model would call them and the
  // client (e.g. Claude Code) would get a tool_use it never offered. They
  // are dropped, as on the Messages → Responses route.
  const droppedNames = new Set<string>();
  const tools: any[] = [];
  for (const tool of req.tools || []) {
    if (!tool) continue;
    if (tool.type && tool.type !== 'custom') {
      if (tool.name) droppedNames.add(tool.name);
      continue;
    }
    tools.push({
      type: 'function' as const,
      function: {
        name: tool.name,
        description: tool.description || '',
        parameters: tool.input_schema,
      },
    });
  }
  if (tools.length) result.tools = tools;

  // Transform tool_choice. PS fork (#73): naming a dropped tool is a 400;
  // when every tool was dropped, auto / any / none are not sent either
  // (OpenAI-compatible APIs reject tool_choice without tools).
  const choice = req.tool_choice;
  const allDropped = droppedNames.size > 0 && !tools.length;
  if (choice?.type === 'tool' && droppedNames.has(choice.name)) {
    throw new MessagesAdapterRequestError(
      `tool_choice names tool '${choice.name}', a server tool or ` +
        'Anthropic-defined tool, which is not available on this provider'
    );
  }
  if (choice && !allDropped) {
    if (choice.type === 'none') {
      result.tool_choice = 'none';
    } else if (choice.type === 'auto') {
      result.tool_choice = 'auto';
    } else if (choice.type === 'any') {
      result.tool_choice = 'required';
    } else if (choice.type === 'tool' && choice.name) {
      result.tool_choice = {
        type: 'function',
        function: { name: choice.name },
      };
    }
  }

  // PS fork (#73): disable_parallel_tool_use → parallel_tool_calls: false
  if (req.tool_choice?.disable_parallel_tool_use === true && result.tools) {
    result.parallel_tool_calls = false;
  }

  // PS fork (#73): extended thinking passes through; providers that support
  // it (e.g. Gemini thinking_config) map it, others drop it.
  if (req.thinking) {
    (result as any).thinking = req.thinking;
  }

  // Transform metadata.user_id
  if (req.metadata?.user_id) {
    result.user = req.metadata.user_id;
  }

  // Transform output_config → response_format + reasoning_effort
  if (req.output_config) {
    if (req.output_config.format?.type === 'json_schema') {
      result.response_format = {
        type: 'json_schema',
        json_schema: req.output_config.format.schema,
      };
    }
    if (req.output_config.effort) {
      result.reasoning_effort = req.output_config.effort;
    }
  }

  return result;
}

/**
 * Transform a single Anthropic message to Chat Completions format
 * Returns an array when tool_result needs to be a separate message
 */
interface TransformContext {
  /** Send documents as `file` parts (see FILE_PART_PROVIDERS). */
  fileParts: boolean;
}

function transformMessage(
  msg: any,
  ctx: TransformContext
): Message | Message[] | null {
  // Simple string content
  if (typeof msg.content === 'string') {
    return { role: msg.role, content: msg.content };
  }

  // Array of content blocks
  if (!Array.isArray(msg.content)) return null;

  const contentParts: ContentType[] = [];
  const toolCalls: any[] = [];
  const toolResults: Message[] = [];
  // PS fork (#73): images and documents returned by tools. A Chat
  // Completions `tool` message carries text only, so they follow the tool
  // messages in a user message.
  const toolMedia: ContentType[] = [];

  for (const block of msg.content) {
    switch (block.type) {
      case 'text':
        contentParts.push({ type: 'text', text: block.text || '' });
        break;

      case 'image':
        contentParts.push(...imageParts(block));
        break;

      // PS fork (#73): documents (PDF, plain text, content blocks) were
      // dropped.
      case 'document':
        contentParts.push(...documentParts(block, ctx));
        break;

      case 'tool_use':
        // Assistant's tool call
        if (block.id && block.name) {
          toolCalls.push({
            id: block.id,
            type: 'function',
            function: {
              name: block.name,
              arguments: JSON.stringify(block.input || {}),
            },
          });
        }
        break;

      case 'tool_result': {
        // Tool results become separate messages with role: tool
        const { text, media } = splitToolResult(block, ctx);
        toolResults.push({
          role: 'tool',
          tool_call_id: block.tool_use_id || '',
          content: text,
        });
        toolMedia.push(...media);
        break;
      }
    }
  }

  // Handle tool results (need to return array). PS fork (#73): content
  // sent alongside tool results follows them as its own message instead of
  // being dropped, after the images and documents the tools returned.
  if (toolResults.length > 0) {
    const rest = [...toolMedia, ...contentParts];
    if (rest.length > 0) {
      toolResults.push({
        role: msg.role,
        content: simplifyContent(rest),
      });
    }
    return toolResults;
  }

  // Handle assistant message with tool calls (all text blocks kept)
  if (toolCalls.length > 0) {
    const text = contentParts
      .filter((p) => p.type === 'text')
      .map((p: any) => p.text || '')
      .join('');
    return {
      role: 'assistant',
      content: (text || null) as any,
      tool_calls: toolCalls,
    };
  }

  // PS fork (#73): a message left empty (e.g. only thinking blocks, which
  // other providers cannot verify) is dropped rather than sent as [].
  if (contentParts.length === 0) return null;

  // Simple text content
  if (contentParts.length === 1 && contentParts[0].type === 'text') {
    return {
      role: msg.role,
      content: (contentParts[0] as any).text || '',
    };
  }

  // Multimodal content
  return {
    role: msg.role,
    content: contentParts,
  };
}

/** A single text part collapses to a string, as before. */
function simplifyContent(parts: ContentType[]): string | ContentType[] {
  if (parts.length === 1 && parts[0].type === 'text') {
    return (parts[0] as any).text || '';
  }
  return parts;
}

function imageParts(block: any): ContentType[] {
  const src = block.source;
  if (src?.type === 'url' && src.url) {
    return [{ type: 'image_url', image_url: { url: src.url } }];
  }
  if (src?.type === 'base64' && src.data) {
    return [
      {
        type: 'image_url',
        image_url: { url: `data:${src.media_type};base64,${src.data}` },
      },
    ];
  }
  // A Files API `file_id` means nothing to another provider.
  return [];
}

/**
 * PS fork (#73): an Anthropic `document` block. Plain text and content
 * sources become text (headed by the title, when there is one); a base64
 * or URL PDF becomes a `file` part for OpenAI / Azure OpenAI and an
 * `image_url` part otherwise (FILE_PART_PROVIDERS). A URL PDF is dropped
 * for OpenAI, whose Chat Completions API cannot fetch one, as is a Files
 * API `file_id`.
 */
function documentParts(block: any, ctx: TransformContext): ContentType[] {
  const src = block.source;
  const title = typeof block.title === 'string' && block.title;
  const heading = (text: string) => (title ? `${title}\n\n${text}` : text);
  if (src?.type === 'text' && typeof src.data === 'string') {
    return [{ type: 'text', text: heading(src.data) }];
  }
  if (src?.type === 'content') {
    const blocks =
      typeof src.content === 'string'
        ? [{ type: 'text', text: src.content }]
        : Array.isArray(src.content)
          ? src.content
          : [];
    const parts: ContentType[] = [];
    for (const b of blocks) {
      if (b?.type === 'text') parts.push({ type: 'text', text: b.text || '' });
      else if (b?.type === 'image') parts.push(...imageParts(b));
    }
    if (title && parts[0]?.type === 'text') {
      parts[0] = { type: 'text', text: heading(parts[0].text || '') };
    }
    return parts;
  }
  const mediaType = src?.media_type || 'application/pdf';
  if (src?.type === 'base64' && src.data) {
    const url = `data:${mediaType};base64,${src.data}`;
    if (ctx.fileParts) {
      return [
        {
          type: 'file',
          file: {
            file_data: url,
            filename: title || 'document.pdf',
          } as any,
        },
      ];
    }
    return [{ type: 'image_url', image_url: { url, mime_type: mediaType } }];
  }
  if (src?.type === 'url' && src.url && !ctx.fileParts) {
    return [
      { type: 'image_url', image_url: { url: src.url, mime_type: mediaType } },
    ];
  }
  return [];
}

/**
 * PS fork (#73): a tool_result as the `tool` message text plus the images
 * and documents it returned (e.g. Claude Code's Read tool on a screenshot
 * or a PDF), which were JSON-encoded into the text before: the model never
 * saw them, and the base64 cost a token per few bytes. Text blocks are
 * joined; the text notes how many attachments follow. Other block types
 * fall back to JSON. Errors are flagged for the model.
 */
function splitToolResult(
  block: any,
  ctx: TransformContext
): { text: string; media: ContentType[] } {
  const c = block.content;
  const media: ContentType[] = [];
  let text: string;
  if (c == null) text = '';
  else if (typeof c === 'string') text = c;
  else if (Array.isArray(c)) {
    const texts: string[] = [];
    for (const b of c) {
      if (b?.type === 'text') texts.push(b.text || '');
      else if (b?.type === 'image') media.push(...imageParts(b));
      else if (b?.type === 'document') {
        for (const part of documentParts(b, ctx)) {
          if (part.type === 'text') texts.push(part.text || '');
          else media.push(part);
        }
      } else texts.push(JSON.stringify(b));
    }
    if (media.length) {
      const n = media.length;
      texts.push(
        n === 1
          ? '[1 attachment from this tool result follows in the next message]'
          : `[${n} attachments from this tool result follow in the next message]`
      );
    }
    text = texts.join('\n');
  } else text = JSON.stringify(c);
  return { text: block.is_error ? `Error: ${text}` : text, media };
}

export default transformMessagesToChatCompletions;
