/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { util } from '@aws-appsync/utils';

/**
 * Forwards the chat attachments resolver's fields (getChatAttachments, and
 * createAssistantAttachmentUpload and getAssistantAttachment, declared in
 * lma-ai-lambda-resolvers.yaml) to its Lambda: the arguments, the verified
 * identity and the field name, which is what the Lambda's access check reads
 * (the same payload as videoKeyframesLambda.js).
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {import('@aws-appsync/utils').LambdaRequest} the request
 */
export function request(ctx) {
    return {
        operation: 'Invoke',
        payload: {
            arguments: ctx.arguments,
            identity: ctx.identity,
            info: { fieldName: ctx.info.fieldName },
        },
    };
}

/**
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {*} the Lambda function response
 */
export function response(ctx) {
    if (ctx.error) {
        util.error(ctx.error.message, ctx.error.type);
    }
    return ctx.result;
}
