"""Voice (spec §9, §10, §12): modality rule, spoken-friendly text, TTS with barge-in, STT, endpointing, and the
push-to-talk state machine. Everything here runs from the CLI (`timmy-core voice …`); in Phase 6 the Swift app
owns the microphone and hotkeys and drives the same state machine over IPC."""
