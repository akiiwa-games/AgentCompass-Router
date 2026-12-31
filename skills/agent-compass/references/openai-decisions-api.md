# OpenAI Decisions API

The [OpenAI Decisions API](https://developers.openai.com/api/reference/resources/decisions) answers predicates,
choices and scores about a shared input. Select the System-One task scorer `openai_decision` to send
`POST {base_url}/v1/decisions` (default `https://api.openai.com`, model `gpt-6-luna`) with
`Authorization: Bearer`. The complete task state is serialized as JSON text; the 11 named profile questions
are a list with typed choices and score levels. The answers become the validated task profile; any refusal,
duplicate or missing answer fails the attempt. The served model is reported when non-empty.

The key comes from `openai_api_key` in scorer-config.json or `OPENAI_API_KEY`, never another scorer's key.
The API bills input tokens and runs only when explicitly chosen; a key alone never enlists it.
It classifies task profiles only; free-form structured requests use the remaining configured cascade.
Configure with `agentcompass scorer --action set --type openai_decision --api-key -` or Settings > System options.
