# MCP Bridge Agent 1 → Agent 2

**Project ini adalah jembatan (bridge) antara Agent 1 (Lead Developer / Otak) dan Agent 2 (Worker Developer / Tangan) yang berjalan sebagai proses terpisah, menggunakan Model Context Protocol (MCP).**

## Tujuan Project

Saat Anda membuka satu agent (mis. Gemini) dan menemukan error saat build/test, Anda tidak perlu memindahkan error secara manual ke agent lain. Cukup gunakan satu command:

```
/openAA perbaiki error di src/app.py
```

Maka Agent 1 akan mendelegasikan tugas perbaikan ke Agent 2 melalui MCP server. Agent 2 akan memperbaiki kode dan mengembalikan hasilnya ke Agent 1.

Cocok untuk skenario:
- **Agent 1 (Otak/Lead Developer)**: menganalisis, merancang, memecah tugas, memverifikasi hasil
- **Agent 2 (Tangan/Worker Developer)**: mengeksekusi perbaikan, menulis kode, menjalankan build/test

Dua agent dapat berjalan sebagai proses terpisah, bahkan menggunakan model AI yang berbeda (Gemini ↔ OpenCode, Claude ↔ Codex, dll.).

Agnostik: works with **Gemini, OpenCode, Codex, Claude, dan semua agent lain** yang support MCP client.

## Struktur

```
mcp-bridge/
├── oaa.py           # CLI satu command (buat tugas + tunggu hasil)
├── oaa.bat          # Windows wrapper
├── server.py        # MCP stdio server (4 tool: fix, run, result, status)
├── worker.py        # Agent 2 worker: poll tugas & eksekusi perbaikan
├── requirements.txt # cuma butuh paket 'mcp'
├── mcp.config.json  # konfigurasi gabungan MCP
├── config.opencode.json
├── config.claude.json
├── config.codex.json
├── config.gemini.json
└── README.md
```

## Install (satu kali)

```bash
cd mcp-bridge
pip install -r requirements.txt
```

## Cara Pakai - Satu Command

Buka terminal di folder proyek, lalu:

```bash
python oaa.py "perbaiki error di src/app.py"
```

Atau dengan file dan konteks:

```bash
python oaa.py "ModuleNotFoundError: foo" -f src/app.py -c "import foo di baris 1"
```

Tanpa tunggu hasil:

```bash
python oaa.py "perbaiki error" --no-wait
```

Cek hasil nanti:

```bash
python oaa.py --status <task-id>
```

Di Windows bisa pakai `oaa.bat`:

```bash
oaa.bat "perbaiki error di src/app.py"
```

Di dalam Gemini CLI, gunakan perintah:

```
/openAA perbaiki error di src/app.py
```

## Alur Kerja

1. Anda ketik `python oaa.py "<tugas>"` → tugas dibuat di `.mcp-tasks/<id>.json`
2. Agent 2 (jalankan `python worker.py` di terminal terpisah) ambil tugas, perbaiki, tandai `completed`
3. OAA menampilkan hasil dari Agent 2

## Untuk Setiap Agent (Gemini / OpenCode / Codex / Claude)

Salin isi `config.<agent>.json` ke konfigurasi MCP milik agent Anda. Contoh untuk OpenCode:

```json
{
  "mcpServers": {
    "bridge-agent2": {
      "command": "python",
      "args": ["mcp-bridge/server.py"],
      "env": { "AGENT2_CMD": "", "POLL_INTERVAL": "3" }
    }
  }
}
```

Kemudian di chat agent, gunakan tool MCP `fix` dengan error dan file. Atau lebih simpel: gunakan `python oaa.py` dari terminal.

## Tool `list_agents` (Auto-deteksi AI Agent)

Server bisa scan otomatis AI agent yang terinstall di sistem:

```bash
# Via MCP tool list_agents, atau langsung cek executable:
python -c "
import shutil
for exe in ['gemini', 'codex', 'claude', 'opencode']:
    p = shutil.which(exe)
    print(f'{exe}: {p or \"tidak ditemukan\"}')
"
```

Hasil contoh:
```
gemini: D:\nodejs_global\gemini.ps1
opencode: D:\nodejs_global\opencode.ps1
codex: tidak ditemukan
claude: tidak ditemukan
```

## Hemat Token

- Nama tool singkat: `fix`, `run`, `result`, `status`
- Parameter singkat: `error`, `file`, `context`, `id`, `cmd`
- Output `run` dipotong maks 4000 karakter
- Semua data JSON ringan di `.mcp-tasks/`
