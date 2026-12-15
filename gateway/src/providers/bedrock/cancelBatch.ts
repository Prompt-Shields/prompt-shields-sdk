import { CancelBatchResponse, ErrorResponse } from '../types';
import { BedrockErrorResponseTransform } from './chatComplete';
import { BedrockErrorResponse } from './embed';
import { requestPath } from '../../utils/requestPath';

export const BedrockCancelBatchResponseTransform = (
  response: Response | BedrockErrorResponse,
  responseStatus: number,
  _responseHeaders: Headers,
  _strictOpenAiCompliance: boolean,
  gatewayRequestUrl: string
): CancelBatchResponse | ErrorResponse => {
  if (responseStatus !== 200) {
    const errorResponse = BedrockErrorResponseTransform(
      response as BedrockErrorResponse
    );
    if (errorResponse) return errorResponse;
  }
  const batchId = decodeURIComponent(
    requestPath(gatewayRequestUrl).split('/v1/batches/')[1].split('/')[0]
  );

  return {
    status: 'success',
    object: 'batch',
    id: batchId,
  };
};
