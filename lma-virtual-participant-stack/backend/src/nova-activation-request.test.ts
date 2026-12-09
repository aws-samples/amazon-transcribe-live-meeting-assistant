/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The request a wake-phrase activation hands to Nova as a text message.
 *
 * In wake-phrase mode the system prompt (WAKE_PHRASE_MODE_PROMPT) tells the
 * model to answer only what is addressed to it by wake phrase or by name, and
 * Amazon Nova 2.5 Sonic applies that to the activation's text message too. So
 * the message carries the wake phrase the participant said; without it the
 * model declines the request as unaddressed.
 */
import { strict as assert } from 'node:assert';
import { afterEach, beforeEach, mock, test } from 'node:test';
import { NovaAgent, WAKE_PHRASE_MODE_PROMPT } from './nova-agent.js';
import { setLogSink } from './logger.js';

beforeEach(() => {
    mock.method(console, 'log', () => {});
    mock.method(console, 'warn', () => {});
    mock.method(console, 'error', () => {});
    setLogSink(() => {});
});

afterEach(() => {
    mock.restoreAll();
    setLogSink(null);
});

/** A wake-phrase agent with an open session, recording the text messages it sends. */
function activatedAgent(): { agent: any; sent: string[] } {
    const agent = new NovaAgent({
        modelId: 'amazon.nova-2-5-sonic',
        systemPrompt: 'You are Alex, an AI meeting assistant.',
        activationMode: 'wake_phrase',
        meetingMode: 'normal',
    }) as any;
    const sent: string[] = [];
    agent.sendUserMessage = (text: string) => { sent.push(text); };
    // A session that is already open, as after the pre-connect on a partial.
    agent.openAssistantSession = async () => true;
    agent.session = agent.newSessionData();
    agent.session.isActive = true;
    agent._isActive = true;
    return { agent, sent };
}

async function activateWith(context: string): Promise<string[]> {
    const { agent, sent } = activatedAgent();
    try {
        await agent.activate(30, context);
    } finally {
        agent.stopped = true;
        agent.activationWindow.stop();
    }
    return sent;
}

test('the activation request keeps the wake phrase it was addressed with', async () => {
    const sent = await activateWith(
        'Hey Alex, please explain in detail how a jet engine works, step by step.',
    );
    assert.deepEqual(sent, ['hey alex please explain in detail how a jet engine works step by step']);
});

test('the activation request starts with the wake phrase whichever configured phrase was said', async () => {
    const sent = await activateWith('OK Alex, what is the capital city of Australia?');
    assert.equal(sent.length, 1);
    assert.match(sent[0], /^ok alex /);
    assert.ok(sent[0].endsWith('what is the capital city of australia'));
});

test('a wake phrase with no request after it sends no message', async () => {
    assert.deepEqual(await activateWith('Hey Alex.'), []);
    assert.deepEqual(await activateWith('Hey Alex, hi.'), []);
    // Recognised as a wake phrase too: nothing is left once it is removed.
    assert.deepEqual(await activateWith('OK Alex.'), []);
    assert.deepEqual(await activateWith('Hello Alex!'), []);
});

test('the request is one the wake-phrase prompt counts as addressed', async () => {
    // The prompt the request is read against names the wake phrase as what
    // makes a request addressed; the request has to carry one.
    assert.match(WAKE_PHRASE_MODE_PROMPT, /addressed to you - with your wake phrase/);
    const [request] = await activateWith('Hello Alex, summarize the last ten minutes.');
    assert.ok(request.startsWith('hello alex'), request);
});
