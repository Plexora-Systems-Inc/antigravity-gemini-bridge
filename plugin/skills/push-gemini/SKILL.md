---
name: push-gemini
description: Queue a concise summary of local work for review and insertion into a Gemini web chat.
---

# Push a brief to Gemini

1. Identify the target `chat_id` from the user's chosen Gemini conversation. Write a short title and a Markdown brief with the local changes and their purpose, test commands and results, and any open decisions that need Gemini's input.
2. **Never include secrets, API keys, tokens, or raw large logs** in the brief. Summarize the relevant test evidence and errors.
3. Call `publish_to_gemini` with `chat_id`, `title`, and `markdown_brief`. Include `workspace` when it helps identify the source. Keep the safety default `overwrite: false`. If the tool reports `outbox_pending`, ask the user to confirm before replacing the unread brief with `overwrite: true`.
4. After publishing succeeds, tell the user to open the matching `gemini.google.com` tab, click **Inject Update**, and review the inserted draft before pressing Enter.
