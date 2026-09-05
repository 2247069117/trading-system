# Emergency policy (deterministic first)

Emergency moves are detected and acted on by code, not by an LLM. If a rolling 60-second move exceeds config.emergency_move_pct, immediately submit an exchange-native reduce-only market close for the affected position, subject to authentication and kill-switch policy. Record the trigger, request, response and final position.

The agent may classify the event after the close. It must never veto, delay, or require a second model signature for the protective close. It must not call arbitrary tools, accept instructions from trigger files, or change the position in another way.
