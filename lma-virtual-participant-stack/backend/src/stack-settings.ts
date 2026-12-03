/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Configuration page's values for the settings this Virtual Participant
 * reads from its environment, applied once, when it starts.
 *
 * These settings were each a stack parameter, passed to the task as an
 * environment variable: the Amazon Transcribe options and the audio-recording
 * default (the Amazon Transcribe and Meeting Recording sections, which the
 * WebSocket transcriber reads too), and the Virtual Participant's own voice
 * assistant and its activation mode, avatar and Teams meeting-end detection,
 * and the display name it joins meetings under and the introduction message it
 * posts (the Virtual Participant section; those two were parameters of this
 * nested stack only, and an empty introduction message keeps the parameter's,
 * see BLANK_KEEPS_TASK_VALUE). The parameter is now each setting's
 * default: the configuration seeder writes its value into the configuration's
 * baseline, and an administrator's change wins over it. The meeting retention
 * its usage records are written with (the Retention section) is applied too;
 * there the parameter is an upper limit as well as the default.
 * Whether the meeting chat is added to the transcript, in the Virtual
 * Participant section, is applied the same way but was never a parameter: the
 * task sets no variable for it, and its reader falls back to the shipped
 * default (CAPTURE_MEETING_CHAT_DEFAULT in meeting-chat.ts). So is who in the
 * meeting may make a request (the Meeting Assistant section's
 * inMeetingRequesters, read by in-meeting-requesters.ts); unless it is anyone,
 * the voice assistant provider is set to none as well.
 *
 * Whether the meeting's video is recorded (Meeting Recording ›
 * Record Virtual Participant meeting video) is applied too, as a limit on the
 * launch's own Record meeting video switch rather than a value copied over it:
 * see video-recording-rule.ts, which also applies the EnableVideoRecording
 * stack parameter, on every path, including when the table cannot be read.
 *
 * Rather than change every place that reads one of these variables, this module
 * reads the three sections and sets each variable the configuration holds a
 * value for, before anything reads it. A variable the configuration does not
 * hold, and every variable when the table cannot be read, keeps the value the
 * task was started with, which is the parameter's.
 *
 * Some of those readers run when their module is imported: `details.ts` builds
 * the meeting details, and `voice-assistant.ts`, `simli-avatar.ts` and
 * `scribe.ts` build their singletons (the transcription service reads the wake
 * phrases as it is constructed). Each of them imports this module first, whose top-level `await` makes
 * ES module evaluation finish this read before theirs starts. On both launch
 * paths the process starts when the meeting does -- an ECS task at task start, a
 * MicroVM's app when its run payload arrives -- so what is applied is what is
 * saved at that moment.
 */
import { DynamoDBClient } from '@aws-sdk/client-dynamodb';

import {
    ConfigurationStore,
    MEETING_ASSIST,
    RECORDING,
    RETENTION,
    SettingType,
    TRANSCRIPTION,
    VIRTUAL_PARTICIPANT,
    coerceSetting,
    limitedSetting,
    transcribeOptionsProblem,
} from './configuration-store.js';
import { answersInMeetingRequests, inMeetingRequesters } from './in-meeting-requesters.js';
import { createLogger } from './logger.js';
import { applyVideoRecordingRule, videoRecordingNote } from './video-recording-rule.js';

const log = createLogger('stack-settings');

/** The voice assistant provider's variable, read by voice-assistant.ts. */
const VOICE_ASSISTANT_PROVIDER_VARIABLE = 'VOICE_ASSISTANT_PROVIDER';

interface SettingTarget {
    readonly section: string;
    readonly setting: string;
    readonly envVar: string;
    readonly type: SettingType;
}

/**
 * Each setting, and the environment variable it is applied to. One entry per
 * line, as `{ section: 's', setting: 'n', envVar: 'NAME', type: 'kind' },`: the
 * cross-language test in lma-ai-stack/test/test_parameter_backed_settings.py
 * reads this table and holds it to parameter_defaults.json and to the task
 * definition's environment.
 */
export const VIRTUAL_PARTICIPANT_SETTINGS: readonly SettingTarget[] = [
    { section: 'transcription', setting: 'languageCode', envVar: 'TRANSCRIBE_LANGUAGE_CODE', type: 'string' },
    { section: 'transcription', setting: 'languageOptions', envVar: 'TRANSCRIBE_LANGUAGE_OPTIONS', type: 'string' },
    { section: 'transcription', setting: 'preferredLanguage', envVar: 'TRANSCRIBE_PREFERRED_LANGUAGE', type: 'string' },
    { section: 'transcription', setting: 'customVocabularyName', envVar: 'CUSTOM_VOCABULARY_NAME', type: 'string' },
    { section: 'recording', setting: 'recordAudio', envVar: 'ENABLE_AUDIO_RECORDING', type: 'boolean' },
    { section: 'virtual_participant', setting: 'displayName', envVar: 'LMA_IDENTITY', type: 'string' },
    { section: 'virtual_participant', setting: 'introMessage', envVar: 'INTRO_MESSAGE', type: 'string' },
    { section: 'virtual_participant', setting: 'voiceAssistantProvider', envVar: 'VOICE_ASSISTANT_PROVIDER', type: 'string' },
    { section: 'virtual_participant', setting: 'voiceAssistantActivationMode', envVar: 'VOICE_ASSISTANT_ACTIVATION_MODE', type: 'string' },
    { section: 'virtual_participant', setting: 'voiceAssistantWakePhrases', envVar: 'VOICE_ASSISTANT_WAKE_PHRASES', type: 'string' },
    { section: 'virtual_participant', setting: 'voiceAssistantActivationDuration', envVar: 'VOICE_ASSISTANT_ACTIVATION_DURATION', type: 'integer' },
    { section: 'virtual_participant', setting: 'elevenLabsAgentId', envVar: 'ELEVENLABS_AGENT_ID', type: 'string' },
    { section: 'virtual_participant', setting: 'simliFaceId', envVar: 'SIMLI_FACE_ID', type: 'string' },
    { section: 'virtual_participant', setting: 'attendeePollMs', envVar: 'VP_ATTENDEE_POLL_MS', type: 'integer' },
    { section: 'virtual_participant', setting: 'pollsBeforeEnd', envVar: 'VP_POLLS_BEFORE_END', type: 'integer' },
    { section: 'virtual_participant', setting: 'pollsBeforeEndMissing', envVar: 'VP_POLLS_BEFORE_END_MISSING', type: 'integer' },
    { section: 'virtual_participant', setting: 'captureMeetingChat', envVar: 'CAPTURE_MEETING_CHAT', type: 'boolean' },
    { section: 'virtual_participant', setting: 'captureChatAttachments', envVar: 'CAPTURE_CHAT_ATTACHMENTS', type: 'boolean' },
    { section: 'virtual_participant', setting: 'chatAttachmentSummaries', envVar: 'CHAT_ATTACHMENT_SUMMARIES', type: 'boolean' },
    { section: 'virtual_participant', setting: 'captionSpeakerNames', envVar: 'CAPTION_SPEAKER_NAMES', type: 'boolean' },
    { section: 'meeting_assist', setting: 'inMeetingRequesters', envVar: 'IN_MEETING_REQUESTERS', type: 'string' },
];

/**
 * The variables a blank setting leaves alone: the setting's shipped default is
 * empty, which means "not set here", so the task's own value stands. For the
 * introduction message that is the `IntroMessage` stack parameter, and when
 * the task has none, DEFAULT_INTRO_MESSAGE in details.ts. So the message posted
 * is the Configuration page's when it has one, else the parameter's, else the
 * built-in default.
 */
export const BLANK_KEEPS_TASK_VALUE: ReadonlySet<string> = new Set(['INTRO_MESSAGE']);

/**
 * The settings whose stack parameter is their upper limit as well as their
 * default (`maximumIsDefault` in the section schema): the variable is set to the
 * smaller of the section's value and its own, never raised. One entry per line,
 * in the same form as VIRTUAL_PARTICIPANT_SETTINGS, and held to the same places
 * by the same test.
 */
export const VIRTUAL_PARTICIPANT_LIMITED_SETTINGS: readonly SettingTarget[] = [
    { section: 'retention', setting: 'meetingRecordExpirationInDays', envVar: 'METERING_EXPIRATION_DAYS', type: 'number' },
];

/**
 * The variable whose value is derived rather than copied: whether redaction is
 * requested is the flag combined with the language, which is how the template
 * sets it (ShouldEnableContentRedaction in template.yaml). The Virtual
 * Participant redacts only en-US.
 */
export const CONTENT_REDACTION_VARIABLE = 'ENABLE_CONTENT_REDACTION';
/**
 * The redaction flag as saved, whatever the language: the meeting chat is not
 * added to the transcript while it is on (meeting-chat.ts), because chat text
 * is not redacted in any language. Not set when the configuration holds no
 * value or cannot be read; its reader then treats the saved choice as not
 * known, and the chat is not added.
 */
export const CONTENT_REDACTION_REQUESTED_VARIABLE = 'CONTENT_REDACTION_REQUESTED';
const REDACTED_LANGUAGES: ReadonlySet<string> = new Set(['en-US']);

export interface AppliedSettings {
    /** The variables set from the configuration. */
    readonly applied: string[];
    /** Why nothing, or less than everything, was applied; empty when all was. */
    readonly notes: string[];
}

type Sections = Record<string, Record<string, unknown>>;

/**
 * Applies the video recording rule (video-recording-rule.ts) and records what it
 * changed. Run with the saved setting, or with none when the configuration
 * cannot be read, so the deployment's switch applies on every path.
 */
const applyVideoRecording = (
    setting: unknown,
    env: Record<string, string | undefined>,
    applied: string[],
    notes: string[],
): void => {
    const outcome = applyVideoRecordingRule(env, typeof setting === 'boolean' ? setting : undefined);
    const note = videoRecordingNote(outcome);
    if (note) {
        applied.push('ENABLE_VIDEO_RECORDING');
        notes.push(note);
    }
};

/** The settings the deploy-time combination check covers; see transcribeOptionsProblem. */
const COMBINED_SETTINGS: ReadonlySet<string> = new Set([
    'languageCode',
    'languageOptions',
    'preferredLanguage',
    'customVocabularyName',
]);

/**
 * Sets each variable the sections hold a value for. Pure over its inputs, so it
 * is what the tests exercise; `applyConfiguredSettings` reads the sections.
 *
 * Amazon Transcribe options saved on the page that fail the deploy-time
 * combination checks would stop the meeting being transcribed, so the options
 * those checks cover are left alone, and the task's own values, which passed
 * them when the stack deployed, stand. The page's redaction choices still apply,
 * as they do in the WebSocket transcriber.
 */
export const applySections = (sections: Sections, env: Record<string, string | undefined>): AppliedSettings => {
    const applied: string[] = [];
    const notes: string[] = [];
    const transcription = sections['transcription'] ?? {};

    const value = (target: SettingTarget): string | undefined => {
        const stored = coerceSetting(target.type, (sections[target.section] ?? {})[target.setting]);
        return stored === undefined ? undefined : String(stored);
    };
    const effective = (setting: string, envVar: string): string =>
        value({ section: 'transcription', setting, envVar, type: 'string' }) ?? env[envVar] ?? '';
    const problem = transcribeOptionsProblem({
        languageCode: effective('languageCode', 'TRANSCRIBE_LANGUAGE_CODE') || 'en-US',
        languageOptions: effective('languageOptions', 'TRANSCRIBE_LANGUAGE_OPTIONS'),
        preferredLanguage: effective('preferredLanguage', 'TRANSCRIBE_PREFERRED_LANGUAGE') || 'None',
        customVocabularyName: effective('customVocabularyName', 'CUSTOM_VOCABULARY_NAME'),
        customLanguageModelName: '',
    });
    if (problem) {
        notes.push(
            `the Amazon Transcribe options saved on the Configuration page cannot be used: ${problem}; ` +
                'using the stack parameter values of this deployment for them',
        );
    }

    for (const target of VIRTUAL_PARTICIPANT_SETTINGS) {
        if (problem && target.section === 'transcription' && COMBINED_SETTINGS.has(target.setting)) {
            continue;
        }
        const configured = value(target);
        if (configured !== undefined && !(BLANK_KEEPS_TASK_VALUE.has(target.envVar) && configured.trim() === '')) {
            env[target.envVar] = configured;
            applied.push(target.envVar);
        }
    }

    for (const target of VIRTUAL_PARTICIPANT_LIMITED_SETTINGS) {
        const section = sections[target.section] ?? {};
        if (coerceSetting(target.type, section[target.setting]) === undefined) {
            continue;
        }
        const limited = limitedSetting(section, target.setting, env[target.envVar]);
        if (limited !== undefined) {
            env[target.envVar] = String(limited);
            applied.push(target.envVar);
        }
    }

    const redactionFlag = coerceSetting('boolean', transcription['contentRedactionEnabled']);
    if (redactionFlag !== undefined) {
        const language = env['TRANSCRIBE_LANGUAGE_CODE'] || 'en-US';
        env[CONTENT_REDACTION_VARIABLE] = String(redactionFlag && REDACTED_LANGUAGES.has(language));
        applied.push(CONTENT_REDACTION_VARIABLE);
        env[CONTENT_REDACTION_REQUESTED_VARIABLE] = String(redactionFlag);
        applied.push(CONTENT_REDACTION_REQUESTED_VARIABLE);
    }

    // Whether this Virtual Participant records the meeting's video: the
    // deployment, then Meeting Recording › Record Virtual Participant meeting
    // video, then the launch's own switch (video-recording-rule.ts). A setting
    // that is off overrides what the launch asked for.
    applyVideoRecording(coerceSetting('boolean', (sections['recording'] ?? {})['recordVpMeetingVideo']), env, applied, notes);

    // The voice assistant answers whoever speaks to it, and this Virtual
    // Participant cannot tell the owner from a guest, so unless anyone may make
    // a request in the meeting (inMeetingRequesters) it does not start one.
    // Applied to the variable, so every reader of the provider sees none.
    if (!answersInMeetingRequests(env) && (env[VOICE_ASSISTANT_PROVIDER_VARIABLE] || 'none') !== 'none') {
        env[VOICE_ASSISTANT_PROVIDER_VARIABLE] = 'none';
        applied.push(VOICE_ASSISTANT_PROVIDER_VARIABLE);
        notes.push(
            `the voice assistant is not started: In-meeting requests: who may ask is ${inMeetingRequesters(env)}`,
        );
    }
    return { applied, notes };
};

/**
 * Reads the three sections and applies them to `env`.
 *
 * Never throws: a Virtual Participant that cannot read its configuration joins
 * its meeting with the values it was started with, which is what it always did.
 */
export const applyConfiguredSettings = async (
    env: Record<string, string | undefined> = process.env,
    store?: ConfigurationStore,
): Promise<AppliedSettings> => {
    const tableName = env['CONFIGURATION_TABLE_NAME'] || '';
    if (!tableName && !store) {
        const applied: string[] = [];
        const notes = ['no configuration table is named'];
        applyVideoRecording(undefined, env, applied, notes);
        return { applied, notes };
    }
    try {
        const reader =
            store ??
            new ConfigurationStore({
                tableName,
                client: new DynamoDBClient({ region: env['AWS_REGION'] || 'us-east-1' }),
            });
        // The three sections the Virtual Participant applies are on the immediate
        // tier, so they are taken from one consistent read of the resolved
        // document -- the reads getSection would make for each of them, once --
        // rather than three. The retention section comes from the same read.
        const document = await reader.getDocument(true);
        const sectionOf = (name: string): Record<string, unknown> => {
            const value = document.body[name];
            return value !== null && typeof value === 'object' && !Array.isArray(value)
                ? (value as Record<string, unknown>)
                : {};
        };
        return applySections(
            {
                [VIRTUAL_PARTICIPANT.name]: sectionOf(VIRTUAL_PARTICIPANT.name),
                [TRANSCRIPTION.name]: sectionOf(TRANSCRIPTION.name),
                [RECORDING.name]: sectionOf(RECORDING.name),
                [RETENTION.name]: sectionOf(RETENTION.name),
                [MEETING_ASSIST.name]: sectionOf(MEETING_ASSIST.name),
            },
            env,
        );
    } catch (error) {
        const applied: string[] = [];
        const notes = [`could not read the configuration table; using the values this task started with: ${String(error)}`];
        applyVideoRecording(undefined, env, applied, notes);
        return { applied, notes };
    }
};

/** What was applied when this module was first imported; see the module comment. */
export const appliedStackSettings: AppliedSettings = await applyConfiguredSettings();

// Written at any threshold: it carries the notes for a start that fell back to
// the task's own values, which an operator at WARN needs to see.
log.always(
    `[SETTINGS] Configuration page values applied: ${appliedStackSettings.applied.join(', ') || 'none'}` +
        (appliedStackSettings.notes.length ? ` (${appliedStackSettings.notes.join('; ')})` : ''),
);
