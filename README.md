<p align="center">
  <img src="assets/banner.png" alt="snaky" width="100%">
</p>

# snaky 🐍

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/MCP-server-96E16E?style=for-the-badge" alt="MCP server">
  <img src="https://img.shields.io/badge/Postgres-pgvector-4169E1?style=for-the-badge&logo=postgresql&logoColor=white" alt="Postgres with pgvector">
  <img src="https://img.shields.io/badge/Discord-bot-5865F2?style=for-the-badge&logo=discord&logoColor=white" alt="Discord bot">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=for-the-badge" alt="License: MIT"></a>
  <a href="README.ko.md"><img src="https://img.shields.io/badge/Lang-한국어-2E8C4E?style=for-the-badge" alt="한국어"></a>
</p>

**The team wiki that writes itself.** snaky reads your team's Discord, GitHub, and Notion, then writes a wiki with a link back to the source of each fact. Ask it a question from Claude Code, Discord, or your terminal.

Bring your own models. snaky works with any OpenAI-compatible endpoint, and setup can install a local embedding model through Ollama.

<table>
<tr><td><b>A wiki with receipts</b></td><td>An LLM sorts records into topics, decisions, people, and meetings. Footnotes link to the original message, PR, or page. Each wiki is a git repo, so you can read its history and roll it back.</td></tr>
<tr><td><b>Discord without the small talk</b></td><td>At 3 AM and 3 PM, snaky reads each channel and writes one digest per topic: what you decided, why, and who does what next. You search the digests and can open the messages behind them.</td></tr>
<tr><td><b>Search by word or meaning</b></td><td>Keyword and vector search run together on Postgres. Notion database properties count too, so you can search by owner or status.</td></tr>
<tr><td><b>Works inside your AI tools</b></td><td>Claude Code and other MCP clients can search records, read wiki pages, and open sources.</td></tr>
<tr><td><b>Invite teammates with a code</b></td><td>Send one command and a team code. Your teammate signs in through the browser, and you can disconnect them at any time.</td></tr>
<tr><td><b>Admits what it doesn't know</b></td><td>The Discord bot and terminal chat cite their sources. If they find no evidence, they say so and show the closest records.</td></tr>
</table>

---

## Quick Install

You need [uv](https://docs.astral.sh/uv/), git, and Docker. You can skip Docker if you run your own Postgres with pgvector.

```bash
git clone https://github.com/itzjb/snaky.git
cd snaky
uv tool install .
snaky
```

The first run opens a setup wizard. Pick your language and models, connect your sources, and start the server.

snaky speaks English and Korean. You choose the screen language and the wiki language separately, and you can change both later with `snaky setup language`.

---

## Getting Started

```bash
snaky                # Open the menu: server, chat, team, settings
snaky setup          # Run the setup wizard
snaky serve          # Start collectors, MCP server, and Discord bot
snaky chat           # Ask questions in your terminal
snaky team           # Invite or disconnect teammates
snaky digest         # Digest new Discord messages now
snaky status         # See the queue and the latest wiki change
snaky doctor         # Check the database and model connections
```

## Connect Your Team

Open **Team** in the menu and choose an address. With ngrok, teammates can connect from anywhere. You can also use your own domain or stay on the same Wi-Fi.

With ngrok or your own domain, each teammate does this once:

1. Run the command from your server screen:

   ```bash
   claude mcp add --transport http snaky https://your-team.ngrok-free.app/mcp
   ```

2. Open `/mcp` in Claude Code and choose **Authenticate**.
3. Enter a name and the team code.

> **Heads up:** Anyone with the team code can read all the records snaky has collected. When someone leaves, disconnect them and create a new code.

## How It Updates

| Source | Default schedule |
|--------|------------------|
| GitHub | Every 5 minutes |
| Notion | Every 10 minutes |
| Discord | Digests at 03:00 and 15:00 KST |

snaky updates the wiki after it collects new records. Change the schedule in `~/.config/snaky/snaky.yaml`.

## Maintenance

```bash
snaky reindex                      # Re-embed everything, with no LLM cost
snaky wiki rebuild                 # Rewrite the wiki from all records (uses your LLM)
snaky wiki rollback <space> <sha>  # Return the wiki to an earlier commit
snaky delete                       # Remove snaky's database, wiki, and settings
```

Stop the server before you run `reindex`, `wiki rebuild`, or `delete`.

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
uv run pyright
```

Database tests need Postgres with pgvector. Set `SNAKY_TEST_DATABASE_URL` to point to it.

## License

[MIT](LICENSE)
