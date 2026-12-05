---
name: requirements-and-risks
display_name: Requirements and risks
description: Playbook for a requirements or solution scoping session - the requirements stated, each with a stable ID by type, the gaps the meeting could not close with the question and the person each needs, and a STRIDE threat model of the components discussed. Use when asked what was required, what is still open and who must answer it, what to put on the next meeting's agenda, or what threats and controls were discussed.
playbook:
  suggestFor:
    - requirements review
    - requirements gathering
    - requirements workshop
    - scoping session
    - solution scoping
    - threat model
    - threat modeling
  whiteboards:
    - template: requirements
      title: Requirements
      instructions: Record a requirement only when someone in the meeting stated it or agreed to it, in their words. Raised by is the person who stated it. A requirement the meeting is unsure of is Proposed, not Agreed. Put a requirement whose type is unclear under the type it most plainly is and add the doubt to Open questions.
      assistantUpdates: true
    - template: gaps
      title: Gaps and next agenda
      instructions: A gap is something a requirement, a design choice or a threat depends on that the meeting could not settle - an unknown figure, an undecided option, a person not present. Word each question so that its answer closes the gap. Who must answer is the person or team the meeting said can decide or knows, never someone just because they spoke.
      assistantUpdates: true
    - template: stride
      title: Threat model
      instructions: List only components, data stores, external parties and trust boundaries the meeting mentioned. Give a threat only for a component it applies to. Control is a control the meeting named for that threat; otherwise UNKNOWN, and add a question for it to Open questions.
      assistantUpdates: true
  guidance:
    checks:
      - clarify
      - ask_question
      - risk_probe
      - uncovered_topic
      - action_missing_owner
    assertiveness: balanced
    maxItemsPer10Min: 5
  quickActions:
    - label: Requirements so far
      prompt: List the requirements stated so far, grouped by type (functional, non-functional, constraint, assumption), each with its ID from the Requirements whiteboard when it has one and who stated it.
    - label: Next meeting agenda
      prompt: Turn the open gaps into an agenda for the next meeting - one numbered question per gap, grouped by who must answer it, each with the gap it closes.
    - label: Controls still unknown
      prompt: List the threats in the threat model whose control the meeting did not name, with the component each is about and who could say what the control is.
---

# Requirements and risks

This meeting runs the **Requirements and risks** playbook. The people running it want, by the end, a numbered list of what is required, the gaps that still need an answer with who must give it, and a threat model of what was discussed, each written from what the meeting said.

1. Read the meeting with `current_meeting_transcript` (mode `full`, with `with_timestamps` on) and its agenda with `get_meeting_agenda`. When a diagram or a document was shared on screen, read what was shown with `get_meeting_frames`.
2. Tell a **requirement** (someone stated or agreed it is needed) from a **constraint** (something the solution must live within, such as a region, a budget or a deadline), from an **assumption** (taken as true without being confirmed) and from a **wish** (mentioned without agreement). Name each for what it is.
3. When the meeting's whiteboards can be read (`list_meeting_whiteboards`), refer to a requirement, a gap or a threat by the ID its whiteboard gives it (FR-2, G-1, T-3). Never give one a new number in an answer.
4. A gap needs the question that would close it and who must answer it. When the meeting did not say who can answer, say that nobody was named rather than choosing someone.
5. For the threat model, give a control only when the meeting named it. When it did not, say the control is unknown; do not suggest one as if it had been agreed. You may offer controls to consider when asked, labelled as suggestions.
6. Do not add requirements, components, figures or people that were not mentioned.
