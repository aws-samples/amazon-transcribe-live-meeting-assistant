---
title: "AWS Nova Sonic 2 Voice Assistant Setup Guide"
deployment: [cloud]
---

# AWS Nova Sonic 2 Voice Assistant Setup Guide

## Overview

This guide walks you through setting up the AWS Nova Sonic 2 voice assistant with Strands agent integration in LMA. AWS Nova Sonic 2 provides real-time voice interaction during meetings with access to meeting history, document search, web search, and custom MCP integrations through the Strands agent tool.

## Prerequisites

- LMA deployed (version 0.2.26 and above)
- AWS account with Bedrock access
- Model access enabled in your region for the model the voice assistant uses: Amazon Nova 2.5 Sonic (`amazon.nova-2-5-sonic`) by default, or Nova 2 Sonic if you set Model ID to `amazon.nova-2-sonic-v1:0`

## Key Advantages of AWS Nova Sonic 2

- **Native AWS Integration:** No external API keys or third-party services required
- **Bidirectional Streaming:** Real-time audio processing with low latency
- **Built-in Tool Use:** Native support for tool calling and function execution
- **Cost Effective:** Pay only for what you use with AWS pricing
- **Secure:** All data stays within your AWS environment
- **Async Tool Processing:** Tools execute in background without blocking conversation
- **Pre-Tool Acknowledgment:** Announces tool execution to set user expectations
- **Customizable Config:** Edit system prompts and voice ID in the Nova Sonic Voice Assistant section of the Configuration page

## Step 1: Enable AWS Nova Sonic 2 Model Access

### 1.1 Check Model Availability

1. Go to AWS Bedrock console
2. Navigate to **Model access** in the left sidebar
3. Verify **Amazon Nova 2.5 Sonic** (`amazon.nova-2-5-sonic`), the model LMA uses by default, is available in your region. It is offered in the same regions as Nova 2 Sonic: us-east-1, us-west-2, eu-north-1 and ap-northeast-1
4. If it is not available there, you do not have to move the whole deployment: set
   the **`AmazonNovaSonicRegion`** stack parameter to a region where it is, and
   only the voice assistant's model calls go there. Everything else — the
   transcript store, the meeting assistant, the Nova Sonic configuration you set in
   the LMA UI — stays in the stack's own region. See
   [CloudFormation Parameters](cloudformation-parameters.md#meeting-assist-voice-assistant).

### 1.2 Enable Model Access

1. Click **Manage model access**
2. Find **Amazon Nova 2.5 Sonic** in the list (and **Nova 2 Sonic** too, if you set Model ID to `amazon.nova-2-sonic-v1:0`)
3. Check the box to enable access
4. Click **Save changes**
5. Wait for access to be granted (usually immediate)

## Step 2: Deploy LMA with AWS Nova Sonic 2 Configuration

### 2.1 Required Settings

The voice assistant is chosen in the **Virtual Participant** section of the
[Configuration page](configuration-guide.md), not with stack parameters. The
provider, the activation mode, the wake phrases and the activation duration can
be changed there while the stack runs, with no stack update, and apply to the
next Virtual Participant to start. To change them, an Admin opens the
Configuration page, makes and activates a Custom configuration profile if one is
not already active (**Create profile** in the profile list, then **Activate**;
see [Configuration profiles](configuration-guide.md#configuration-profiles)),
and saves:

| Setting | Value | Description |
|---------|-------|-------------|
| **Virtual Participant › Voice assistant** | Amazon Nova Sonic (`amazon_nova_sonic`) | Enable AWS Nova Sonic 2 voice assistant |
| **Virtual Participant › Voice assistant activation mode** | Wake phrase (`wake_phrase`) or Always listening (`always_active`) | Choose activation mode |

To start a new deployment with these values already set, point the
`CustomConfigPath` stack parameter at a configuration file that holds them; see
[Choosing the default configuration at deploy time](configuration-store.md#choosing-the-default-configuration-at-deploy-time).

That's it! AWS Nova Sonic 2 requires no API keys or external configuration.

### 2.2 Activation Modes

**Wake Phrase Mode** (Recommended)
- Agent activates when user says "Hey Alex"
- Saves costs by only connecting when needed
- Automatically disconnects after configurable timeout (default: 30 seconds)
- Set: **Virtual Participant › Voice assistant activation mode** to **Wake phrase** (`wake_phrase`)

**Always Active Mode**
- Agent is always listening
- Responds immediately without wake phrase
- Higher costs (continuous connection)
- Set: **Virtual Participant › Voice assistant activation mode** to **Always listening** (`always_active`)

### 2.3 Optional Settings

These are also in the **Virtual Participant** section of the Configuration page.

| Setting | Default | Description |
|---------|---------|-------------|
| **Virtual Participant › Seconds the voice assistant stays active** | `30` | Seconds the assistant stays active once idle after a wake phrase; a lookup or an answer still playing does not count against it |
| **Virtual Participant › Wake phrases** | `hey alex,ok alex,hi alex,hello alex` | Comma-separated wake phrases |

## Step 3: Verify Installation

### 3.1 Check the Configuration and CloudFormation Outputs

1. Open the LMA web UI as an Admin, go to the Configuration page, and verify
   that **Virtual Participant › Voice assistant** in the active profile shows
   **Amazon Nova Sonic**
2. Go to AWS CloudFormation console
3. Find your LMA stack
4. Go to the **Outputs** tab
5. Verify this output exists:
   - `DefaultNovaSonicConfig`: Link to view the record holding the shipped configuration
   - `CustomNovaSonicConfig`: Link to view the record holding your custom configuration

### 3.2 Test Voice Assistant

1. Start or join a meeting with the virtual participant
2. Say: **"Hey Alex, are you there?"**
3. The agent should respond with voice
4. Try: **"Hey Alex, what were the action items from our last meeting?"**
5. The agent should:
   - Acknowledge: "Let me search for that information. This may take a moment."
   - Call the strands_agent tool in the background
   - Return results from the Strands Lambda
   - Speak the response naturally

## Step 4: Customize Voice Assistant (Optional)

### 4.1 Access Configuration

Open the LMA web UI as a member of the **Admin** group, go to **Configuration ▸ Configuration** and open the **Nova Sonic Voice Assistant** section (or follow `/#/configuration/settings?section=nova_sonic_config`). Each field shows the setting in force; one you have changed from the shipped default is marked **Changed**, with **Reset to default** beside it, and **Reset section to defaults** puts back every shipped value. Your settings are preserved during stack updates. See the [Configuration Guide](configuration-guide.md).

The settings are stored in the stack's shared configuration table — the shipped ones in its `Config#default` record and yours in the `Config#custom` profile, as the `nova_sonic_config` section — compressed, so they are edited on the page rather than in the DynamoDB console. The `DefaultNovaSonicConfig` and `CustomNovaSonicConfig` stack outputs link to those two records, which show who last saved each one and when. See [Unified Configuration Store](configuration-store.md).

### 4.2 Customizable Settings

These are the settings the page edits, under the names the configuration stores them by:

| Attribute | Type | Description | Example |
|-----------|------|-------------|---------|
| `systemPrompt` | String | Custom system prompt for the voice assistant | "You are Jamie, a friendly meeting assistant" |
| `promptMode` | String | How to apply custom prompt: `base`, `inject`, or `replace` | `inject` |
| `voiceId` | String | Nova Sonic voice ID (see available voices below) | `tiffany` |
| `modelId` | String | Bedrock model ID. Defaults to Amazon Nova 2.5 Sonic; `amazon.nova-2-sonic-v1:0` selects Nova 2 Sonic | `amazon.nova-2-5-sonic` |
| `endpointingSensitivity` | String | Turn-taking sensitivity: `HIGH`, `MEDIUM`, or `LOW` | `MEDIUM` |
| `meetingMode` | String | Meeting behavior mode: `normal`, `group`, or `translator` (default: `normal`) | `group` |
| `translatorLanguageA` | String | First language for Translator Mode (default: `English`) | `English` |
| `translatorLanguageB` | String | Second language for Translator Mode (default: `Spanish`) | `Spanish` |

### 4.3 Prompt Modes Explained

**Base Mode** (Simple Replacement)
- Uses your custom prompt as-is
- Falls back to default if no custom prompt provided
- **Use when**: You want complete control over the prompt

**Inject Mode** (Append to Default)
- Appends your custom instructions to the default prompt
- Preserves default behavior + adds your customizations
- **Use when**: You want to add extra instructions without losing defaults

**Replace Mode** (Complete Override)
- Completely replaces the default prompt with yours
- Ignores default prompt entirely
- **Use when**: You need fundamentally different assistant behavior

### 4.4 Turn-Taking Sensitivity (Endpointing)

The `endpointingSensitivity` parameter controls how quickly Nova Sonic detects the end of a user's turn and begins responding. This affects both response latency and the likelihood of interrupting users who are still speaking.

**Available Values:**

| Sensitivity | Pause Duration | Best For |
|-------------|----------------|----------|
| `HIGH` | 1.5 seconds | Quick Q&A, command-and-control, time-sensitive interactions |
| `MEDIUM` (default) | 1.75 seconds | General conversations, customer service, multi-turn discussions |
| `LOW` | 2.0 seconds | Thoughtful conversations, elderly or speech-impaired users, complex problem-solving |

**How It Works:**
- Nova Sonic waits for the specified pause duration after detecting the end of speech before responding
- **Higher sensitivity** = faster responses but more risk of interrupting users who pause while thinking
- **Lower sensitivity** = more patient waiting but slightly slower responses

**When to Adjust:**
- Use `HIGH` for fast-paced interactions where users expect immediate responses
- Use `MEDIUM` (default) for balanced, natural conversations
- Use `LOW` when users need more time to formulate thoughts or have speech patterns with longer pauses

### 4.5 Meeting Modes

The `meetingMode` field controls how the voice assistant behaves in a meeting. There are three modes:

| Mode | Value | Description |
|------|-------|-------------|
| **Normal** | `normal` (default) | Standard assistant — responds to wake phrase or always-active |
| **Group Meeting** | `group` | Passive listening; only speaks when "Alex" is mentioned |
| **Translator** | `translator` | Real-time bidirectional interpreter between two languages |

> **Requires the voice assistant activation mode to be Always listening** (`always_active`) for `group` and `translator` modes to take effect. The mode is **Virtual Participant › Voice assistant activation mode** on the Configuration page; while it is saved as `wake_phrase`, the Nova Sonic Voice Assistant section says those modes are ignored.

---

#### Group Meeting Mode (Passive Listening)

Group Meeting Mode enables Nova to listen passively and only respond when directly addressed. This is ideal for multi-participant meetings where you want the assistant available but not interrupting conversations.

**How It Works:**
- Nova starts **muted** (audio output disabled)
- Listens to all conversation silently
- Only responds when someone mentions "Alex" in their speech
- Automatically unmutes before speaking, re-mutes after

**Configuration:**
```json
{
  "meetingMode": "group",
  "endpointingSensitivity": "LOW"
}
```

**Benefits:**
- ✅ **Non-intrusive** — Won't interrupt conversations between participants
- ✅ **Always available** — Listening and ready when needed
- ✅ **Natural interaction** — Just say "Alex" to get attention
- ✅ **Barge-in support** — Can interrupt Nova mid-sentence if needed

**When to Use:**
- Multi-participant meetings (3+ people)
- Team discussions where assistant is optional
- Scenarios where interruptions would be disruptive

---

#### Translator Mode (Real-Time Bidirectional Interpretation)

Translator Mode turns the voice assistant into a live interpreter. It listens to both parties in a meeting and speaks each utterance back in the other language — no human interpreter required.

**How It Works:**
- Nova listens continuously (always unmuted, no wake-phrase gate)
- Detects the language of each utterance
- Translates and speaks the response in the other language
- Tools are disabled — the assistant focuses entirely on interpretation

**Configuration:**
```json
{
  "meetingMode": "translator",
  "translatorLanguageA": "English",
  "translatorLanguageB": "Spanish"
}
```

**Supported Languages:** Any language supported by Amazon Nova Sonic polyglot voices, including English, Spanish, French, German, Italian, Portuguese, Hindi, Japanese, Korean, Mandarin Chinese, Arabic, and more.

**Benefits:**
- ✅ **No human interpreter needed** — AI handles both directions live
- ✅ **Natural voices** — Nova Sonic polyglot voices sound human
- ✅ **Live transcript** — Every utterance and translation is captured
- ✅ **AI summary** — Post-meeting summary in your preferred language

**When to Use:**
- Meetings with participants who speak different languages
- International partner calls, customer support, cross-border negotiations
- Any scenario where a live interpreter would otherwise be required

**Comparison of all modes:**

| Feature | Normal | Group Meeting | Translator |
|---------|--------|---------------|------------|
| **Activation** | Wake phrase / always-active | Always-active required | Always-active required |
| **Mute behavior** | Per activation mode | Starts muted, unmutes on "Alex" | Always unmuted |
| **Tools** | Full Strands tools | Full Strands tools | Disabled |
| **Use case** | 1-on-1 assistant | Multi-person meetings | Multilingual meetings |

### 4.6 Available Voice IDs

Amazon Nova Sonic supports 16 different voices:

**Polyglot Voices** (Multiple Languages):
- `tiffany` (default) - Female, warm and professional
- `matthew` - Male, clear and authoritative

**English Voices**:
- `amy` - British English, professional
- `olivia` - American English, friendly
- `kiara` - Indian English, clear

**Other Languages**:
- `arjun` - Hindi
- `ambre` - French (France)
- `florian` - French (Canada)
- `beatrice` - Italian
- `lorenzo` - Italian
- `tina` - German
- `lennart` - German
- `lupe` - Spanish (Spain)
- `carlos` - Spanish (Latin America)
- `carolina` - Portuguese (Brazil)
- `leo` - Portuguese (Portugal)

### 4.7 Example Customizations

Each example lists the fields to set in the Nova Sonic Voice Assistant section of the Configuration page, by their stored names; anything not listed keeps its default.

**Example 1: Professional Assistant (Fast Response)**
```json
{
  "systemPrompt": "You are a professional executive assistant. Provide concise, actionable responses. Always confirm understanding before taking action.",
  "promptMode": "replace",
  "voiceId": "matthew",
  "endpointingSensitivity": "HIGH"
}
```

**Example 2: Friendly Team Assistant**
```json
{
  "systemPrompt": "Always end responses with 'Anything else I can help with?' to encourage engagement.",
  "promptMode": "inject",
  "voiceId": "olivia",
  "endpointingSensitivity": "MEDIUM"
}
```

**Example 3: Technical Support (Patient Listening)**
```json
{
  "systemPrompt": "You are a technical support specialist for AWS services. Provide detailed, accurate information. Use technical terminology when appropriate.",
  "promptMode": "replace",
  "voiceId": "tiffany",
  "endpointingSensitivity": "LOW"
}
```

**Example 4: Group Meeting Assistant (Passive Mode)**
```json
{
  "systemPrompt": "You are a helpful meeting assistant. Provide concise, relevant information when asked.",
  "promptMode": "base",
  "voiceId": "tiffany",
  "endpointingSensitivity": "LOW",
  "meetingMode": "group"
}
```

**Example 5: Live Translator (English ↔ Spanish)**
```json
{
  "meetingMode": "translator",
  "translatorLanguageA": "English",
  "translatorLanguageB": "Spanish",
  "voiceId": "tiffany"
}
```

**Example 6: Accessibility-Focused (Maximum Patience)**
```json
{
  "systemPrompt": "You are a patient, supportive assistant. Speak slowly and clearly. Wait for users to finish their thoughts completely.",
  "promptMode": "replace",
  "voiceId": "amy",
  "endpointingSensitivity": "LOW"
}
```

### 4.8 Apply Configuration Changes

1. Change the settings in the **Nova Sonic Voice Assistant** section of the Configuration page
2. Select **Save changes**, then **Save** in the dialog
3. **No redeployment needed** - the next virtual participant to start uses them; one already in a meeting keeps the settings it started with
4. Start a new virtual participant to test

If someone else saved the configuration while you had the page open, the save is refused with a message asking you to reload the page and apply your changes again, rather than replacing what they saved.

## Step 5: Monitor and Troubleshoot

### 4.1 Check Logs

View logs in CloudWatch:

1. Go to AWS CloudWatch console
2. Navigate to **Log Groups**
3. Find the log group for your virtual participant
4. Look for these log messages:
   ```
   ✓ AWS Nova Sonic 2 voice assistant enabled
   ✓ Strands agent tool configured
   🎤 Wake phrase detected: "hey alex"
   🔧 Tool call received: strands_agent
   ⏳ Pre-tool acknowledgment: "Let me search for that information..."
   🔄 Async tool execution started
   ✓ Tool result ready, streaming response
   ```

### 4.2 Check Bedrock Metrics

1. Go to AWS CloudWatch console
2. Navigate to **Metrics** → **Bedrock**
3. View Nova Sonic 2 usage metrics:
   - Invocations
   - Audio duration
   - Tool calls
   - Errors

## Troubleshooting

### Issue: Agent Not Responding to Wake Phrase

**Cause:** Wake phrase detection not working

**Solution:**
- Speak clearly: "Hey Alex" (pause) "your question"
- Check microphone is working in the meeting
- Try: "Hey Alex, are you there?" as a simple test
- Verify **Virtual Participant › Voice assistant activation mode** is **Wake phrase** on the Configuration page
- Check CloudWatch logs for wake phrase detection

### Issue: "Model Access Denied"

**Cause:** model access is not enabled for the configured Model ID (Amazon Nova 2.5 Sonic by default), or is enabled in the wrong region

**Solution:**
- Go to Bedrock console → Model access
- Enable the model the Model ID setting names: Amazon Nova 2.5 Sonic by default
- Wait for access to be granted
- Verify the model is available and enabled in the region the Virtual Participant
  is actually calling. If **`AmazonNovaSonicRegion`** is set, that is the region to
  check — not the stack's. The Virtual Participant logs the one it is using at
  startup, on the `Nova Sonic region:` line, which also names the stack's region
  when the two differ.

### Issue: Tool Execution Timeout

**Cause:** Strands agent taking too long to respond

**Solution:**
- Check Strands Lambda execution time in CloudWatch
- Verify Lambda has sufficient memory and timeout
- Check if knowledge base queries are slow
- Review async tool processing logs

### Issue: No Audio Response

**Cause:** Audio configuration issue

**Solution:**
- Check virtual participant audio setup
- Verify PulseAudio is running
- Review paplay logs in CloudWatch
- Check microphone unmute status

### Issue: Session Closes During Tool Use

**Cause:** Session management issue (fixed in v0.2.27)

**Solution:**
- Upgrade to LMA v0.2.27 or later
- Session now stays open during tool execution
- Async processing prevents blocking

## Architecture

### How It Works

```
User Speech
    ↓
Wake Phrase Detection ("Hey Alex")
    ↓
AWS Nova Sonic 2 Activation
    ↓
User Query → Nova Sonic 2
    ↓
Nova Decides to Use strands_agent Tool
    ↓
Pre-Tool Acknowledgment: "Let me search for that information..."
    ↓
Async Tool Execution (Non-Blocking)
    ↓
Invoke Strands Lambda
    ↓
Lambda Response → Nova Sonic 2
    ↓
Nova Processes Result
    ↓
Voice Response to User
```

### Components

- **AWS Nova Sonic 2:** Handles voice conversation, tool decisions, and bidirectional streaming
- **LMA Backend:** Manages tool execution and Lambda invocation
- **Strands Lambda:** Provides access to meeting history, documents, web search, MCP integrations
- **Virtual Participant:** Captures audio and plays responses in meeting

## Available Capabilities

Once configured, the voice assistant can:

### Meeting History
- **Example:** "What were the action items from our last meeting?"
- **Example:** "What did we discuss in yesterday's meeting?"
- **Example:** "Find meetings with John from last week"

### Document Search
- **Example:** "Search our documents for project requirements"
- **Example:** "What does our policy say about remote work?"
- **Example:** "Find the latest product roadmap"

### Web Search (via Tavily)
- **Example:** "What's the latest news about AI voice agents?"
- **Example:** "Search for AWS Nova Sonic 2 documentation"
- **Example:** "What are the best practices for MCP integrations?"

### Salesforce Integration (via MCP)
- **Example:** "Look up the Amazon account in Salesforce"
- **Example:** "What's the contract status for Acme Corp?"
- **Example:** "Show me recent opportunities"

### Slack Integration (via MCP)
- **Example:** "Check Slack for recent messages in the team channel"
- **Example:** "What did Bob say about the demo?"
- **Example:** "Any urgent messages in Slack?"

### Custom MCP Integrations
- **Example:** "Check Jira for open tickets"
- **Example:** "Look up GitHub issues"
- **Example:** "Query our internal database"

## Security Considerations

### No External API Keys Required

- All processing happens within AWS
- No third-party API keys to manage
- No data leaves your AWS environment
- IAM-based access control

### Token Management

- AWS handles authentication automatically
- Bedrock sessions are encrypted
- Connections close automatically after inactivity
- No persistent storage of conversation data

### Permissions

- Lambda execution role has minimal required permissions
- Strands Lambda access controlled by IAM
- Virtual participant isolated per meeting
- No cross-meeting data access

## Cost Optimization

### Wake Phrase Mode

- **Recommended for most use cases**
- Only connects when activated
- Automatically disconnects after timeout
- Saves ~90% of connection costs

### Always Active Mode

- Use only when immediate response is critical
- Continuous Bedrock connection
- Higher costs
- Consider for high-priority meetings only

### Async Tool Processing

- Tools execute in background (v0.2.27+)
- Nova stays responsive during tool execution
- Better user experience
- No additional cost

### Token Usage

- Pay only for audio duration
- Monitor usage in CloudWatch metrics
- Set budget alerts in AWS Budgets
- Consider wake phrase mode for cost savings

## Advanced Configuration

### Custom Wake Phrases

Set multiple wake phrases, separated by commas, in **Virtual Participant ›
Wake phrases** on the Configuration page, for example
`hey alex,ok alex,hi alex,hello alex`.

### Custom Activation Duration

Set longer activation for complex queries by changing **Virtual Participant ›
Seconds the voice assistant stays active** on the Configuration page, for
example to `60`.

## What's New in v0.2.27

### Enhanced Session Management
- Session stays open during tool use and audio playback
- No more premature disconnections
- Smoother conversation flow

### Async Tool Processing
- Tools execute in background without blocking
- Nova remains responsive during tool execution
- Better user experience for complex queries

### Pre-Tool Acknowledgment
- Nova announces: "Let me search for that information. This may take a moment."
- Sets proper user expectations
- One short preamble sentence, then the tool call; Nova is told never to speak its reasoning, plans or tool names
- Required before every lookup, including follow-up questions in the same conversation
- If Nova has not started speaking within one second of a lookup starting, the Virtual Participant plays a short acknowledgement of its own ("One moment, let me look that up."), spoken by Nova Sonic in the configured voice and rendered once when the Virtual Participant starts. Rendering it opens one short Nova Sonic session each time a Virtual Participant starts, in the background, so it never delays the start. If Amazon Bedrock refuses that session because the account's Nova Sonic streams are all in use (see [Nova Sonic Concurrency Quota](voice-assistant.md#nova-sonic-concurrency-quota)), the render is retried over about half a minute and then skipped, and that meeting has no fallback acknowledgement. It is not played while the assistant is muted or still talking, while a stop request is being handled, or once someone has spoken over the assistant or said something new since the lookup started, and a stop request or barge-in cuts it off like any other assistant speech. A preamble from Nova that arrives after it is dropped, so the room does not hear two.
- Each lookup writes one `[tool-ack]` line to the Virtual Participant's log stream: `source=model` or `source=fallback` with `latency_ms` from the start of the lookup, or `source=none` with the reason nothing was played

## Comparison: AWS Nova Sonic 2 vs ElevenLabs

| Feature | AWS Nova Sonic 2 | ElevenLabs |
|---------|------------------|------------|
| **Setup Complexity** | Simple (2 parameters) | Moderate (API key, agent config) |
| **External Dependencies** | None | ElevenLabs account required |
| **API Keys** | Not required | Required |
| **Data Location** | Stays in AWS | Sent to ElevenLabs |
| **Tool Use** | Native Bedrock tool use | Client-side tool calling |
| **Async Processing** | Yes (v0.2.27+) | Depends on configuration |
| **Cost Model** | AWS Bedrock pricing | ElevenLabs pricing |
| **Voice Quality** | High quality | Very high quality |
| **Customization** | System prompts & 16 voice IDs on the configuration page | Extensive via API |

## Support

For issues specific to:
- **LMA Voice Assistant:** Check LMA documentation and CloudWatch logs
- **AWS Nova Sonic 2:** Check [AWS Bedrock documentation](https://docs.aws.amazon.com/bedrock/)
- **Strands Agent:** Check Strands Lambda logs in CloudWatch
- **Tool Configuration:** Check LMA GitHub repository

## Summary

✅ **What You Get:**
- Real-time voice assistant in meetings
- Access to meeting history and documents
- Web search and MCP integrations
- Natural conversation with AI
- Automatic tool invocation
- Async tool processing (v0.2.27+)

✅ **What You Need:**
- AWS account with Bedrock access
- Model access to Amazon Nova 2.5 Sonic (the default), or to Nova 2 Sonic if Model ID is `amazon.nova-2-sonic-v1:0`
- 2 CloudFormation parameters (`amazon_nova_sonic` + activation mode)
- No external API keys

✅ **Key Features:**
- Wake phrase activation ("Hey Alex")
- Native AWS Bedrock tool use
- Automatic Lambda invocation
- Secure (all in AWS)
- Cost-optimized with wake phrase mode
- Pre-tool acknowledgment
- Async tool execution
- **Customizable prompts and voices from the web UI** (no code changes needed)

✅ **Customization:**
- 3 prompt modes (base, inject, replace)
- 16 voice IDs to choose from
- 3 turn-taking sensitivity levels (HIGH, MEDIUM, LOW)
- **3 meeting modes**: Normal, Group Meeting (passive), Translator (live interpreter)
- Barge-in support (interrupt Nova mid-sentence)
- Edit in the Nova Sonic Voice Assistant section of the Configuration page in the LMA UI
- Changes apply to the next meeting (no redeployment)

That's it! Your meetings now have an AI voice assistant powered by AWS Nova Sonic 2 — from active 1-on-1 conversations, to passive group meeting support, to real-time multilingual interpretation.
