<table align="center">
  <tr>
    <td align="center" width="120">
      <img src="assets/osnm-z.svg" alt="OSNM-Z Mint Bot logo" width="100" />
    </td>
    <td align="center">
      <h1>OSNM-Z</h1>
      <h3>Single-wallet Python CLI for OpenSea NFT mints</h3>
    </td>
  </tr>
</table>

OSNM-Z is a Python tool that you run in a terminal. It mints ERC-721 NFTs from OpenSea
SeaDrop collections for you, at the moment the mint opens. Each run uses **one wallet and
one selected phase**. It supports public sales, signed allowlists, and Merkle allowlists.
Your wallet pays for the mint and gas, and the NFTs arrive in the same wallet.

**You need three things before you start:**

- **A wallet private key.** The tool signs the mint with it.
- **Coins in that wallet.** They pay for the mint price and gas, which is the network fee.
- **An RPC URL.** This is the web address that connects the tool to the blockchain. You get
  one from an RPC provider, and it must be for the same blockchain as the collection.

Follow the steps below from top to bottom. You do steps 1 and 2 only once. For every mint
after that, start at step 3.

<h3 id="install">1. Install the tool</h3>

> **When to do this:** once, well before your first mint.
>
> The sections below cover the major operating systems and commonly used terminals:
> Windows with PowerShell or Command Prompt, Linux with Bash, and macOS with Zsh or
> Bash. **Click the ▸ icon next to your operating system and terminal to expand its
> steps**, then complete each step in order.
>
> You will install two helpers: Git, which downloads the tool, and uv, which installs
> Python and everything else the tool needs.
>
> <details>
> <summary><b>Windows, PowerShell</b></summary>
>
> 1. Open Windows PowerShell 5.1 or PowerShell 7 and check whether Git is installed. If
>    you see a version number, skip step 2:
>
>    ```powershell
>    git --version
>    ```
>
> 2. If Git is unavailable, install it with WinGet:
>
>    ```powershell
>    winget install --id Git.Git -e --source winget
>    ```
>
>    For manual installation, download and run the
>    [official Git for Windows installer](https://git-scm.com/install/windows).
>    Close and reopen PowerShell after installing Git, then run `git --version` again.
>
> 3. Install uv:
>
>    ```powershell
>    powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
>    ```
>
> 4. Close and reopen PowerShell, then confirm that uv is available. You should see a
>    version number:
>
>    ```powershell
>    uv --version
>    ```
>
> 5. Download the tool by cloning its repository:
>
>    ```powershell
>    git clone https://github.com/zunmax/osnm-z.git
>    ```
>
> 6. Enter the cloned project directory:
>
>    ```powershell
>    Set-Location -LiteralPath '.\osnm-z'
>    ```
>
> 7. Install Python 3.12 through uv:
>
>    ```powershell
>    uv python install cpython-3.12-windows-x86_64
>    ```
>
> 8. Install everything the tool needs, in the exact versions it was made for:
>
>    ```powershell
>    uv sync --frozen --python cpython-3.12-windows-x86_64
>    ```
>
> 9. Create your private configuration file, called `.env`:
>
>    ```powershell
>    Copy-Item -LiteralPath '.env.example' -Destination '.env'
>    ```
>
> 10. Open the configuration file in Notepad:
>
>     ```powershell
>     notepad.exe .env
>     ```
>
>     Follow [Wallet setup](#wallet-setup) to fill in the required values and save the file.
>
> </details>
>
> <details>
> <summary><b>Windows, Command Prompt (CMD)</b></summary>
>
> 1. Open Command Prompt and check whether Git is installed. If you see a version number,
>    skip step 2:
>
>    ```bat
>    git --version
>    ```
>
> 2. If Git is unavailable, install it with WinGet:
>
>    ```bat
>    winget install --id Git.Git -e --source winget
>    ```
>
>    For manual installation, download and run the
>    [official Git for Windows installer](https://git-scm.com/install/windows).
>    Close and reopen Command Prompt after installing Git, then run `git --version` again.
>
> 3. Install uv through Windows PowerShell:
>
>    ```bat
>    powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
>    ```
>
> 4. Close and reopen Command Prompt, then confirm that uv is available. You should see a
>    version number:
>
>    ```bat
>    uv --version
>    ```
>
> 5. Download the tool by cloning its repository:
>
>    ```bat
>    git clone https://github.com/zunmax/osnm-z.git
>    ```
>
> 6. Enter the cloned project directory:
>
>    ```bat
>    cd /d "osnm-z"
>    ```
>
> 7. Install Python 3.12 through uv:
>
>    ```bat
>    uv python install cpython-3.12-windows-x86_64
>    ```
>
> 8. Install everything the tool needs, in the exact versions it was made for:
>
>    ```bat
>    uv sync --frozen --python cpython-3.12-windows-x86_64
>    ```
>
> 9. Create your private configuration file, called `.env`:
>
>    ```bat
>    copy ".env.example" ".env"
>    ```
>
> 10. Open the configuration file in Notepad:
>
>     ```bat
>     notepad.exe .env
>     ```
>
>     Follow [Wallet setup](#wallet-setup) to fill in the required values and save the file.
>
> </details>
>
> <details>
> <summary><b>Linux</b></summary>
>
> 1. Open a Bash terminal and check whether Git is installed. If you see a version number,
>    skip step 2:
>
>    ```bash
>    git --version
>    ```
>
> 2. If Git is unavailable, follow the instructions for your distribution.
>
>    On Debian or Ubuntu, update the package index:
>
>    ```bash
>    sudo apt update
>    ```
>
>    Then install Git:
>
>    ```bash
>    sudo apt install git
>    ```
>
>    On Fedora, install Git with DNF instead:
>
>    ```bash
>    sudo dnf install git
>    ```
>
>    For other distributions or manual installation, follow the
>    [official Git for Linux instructions](https://git-scm.com/install/linux).
>    After installing Git, run `git --version` again.
>
> 3. Install uv:
>
>    ```bash
>    curl -LsSf https://astral.sh/uv/install.sh | sh
>    ```
>
>    If `curl` is unavailable, install uv with `wget` instead:
>
>    ```bash
>    wget -qO- https://astral.sh/uv/install.sh | sh
>    ```
>
> 4. Close and reopen the terminal, then confirm that uv is available. You should see a
>    version number:
>
>    ```bash
>    uv --version
>    ```
>
> 5. Download the tool by cloning its repository:
>
>    ```bash
>    git clone https://github.com/zunmax/osnm-z.git
>    ```
>
> 6. Enter the cloned project directory:
>
>    ```bash
>    cd osnm-z
>    ```
>
> 7. Install Python 3.12 through uv:
>
>    ```bash
>    uv python install 3.12
>    ```
>
> 8. Install everything the tool needs, in the exact versions it was made for:
>
>    ```bash
>    uv sync --frozen --python 3.12
>    ```
>
> 9. Create your private configuration file, called `.env`:
>
>    ```bash
>    cp .env.example .env
>    ```
>
> 10. Open `.env` in your preferred plain-text editor, then follow
>     [Wallet setup](#wallet-setup).
>
> </details>
>
> <details>
> <summary><b>macOS</b></summary>
>
> 1. Open Terminal using Zsh or Bash and check whether Git is installed. If you see a
>    version number, skip step 2:
>
>    ```sh
>    git --version
>    ```
>
> 2. If Git is unavailable, install Apple's Command Line Tools, which include Git:
>
>    ```sh
>    xcode-select --install
>    ```
>
>    For manual installation or other package-manager options, follow the
>    [official Git for macOS instructions](https://git-scm.com/install/mac).
>    After installing Git, run `git --version` again.
>
> 3. Install uv:
>
>    ```sh
>    curl -LsSf https://astral.sh/uv/install.sh | sh
>    ```
>
> 4. Close and reopen Terminal, then confirm that uv is available. You should see a version
>    number:
>
>    ```sh
>    uv --version
>    ```
>
> 5. Download the tool by cloning its repository:
>
>    ```sh
>    git clone https://github.com/zunmax/osnm-z.git
>    ```
>
> 6. Enter the cloned project directory:
>
>    ```sh
>    cd osnm-z
>    ```
>
> 7. Install Python 3.12 through uv:
>
>    ```sh
>    uv python install 3.12
>    ```
>
> 8. Install everything the tool needs, in the exact versions it was made for:
>
>    ```sh
>    uv sync --frozen --python 3.12
>    ```
>
> 9. Create your private configuration file, called `.env`:
>
>    ```sh
>    cp .env.example .env
>    ```
>
> 10. Open `.env` in your preferred plain-text editor and follow [Wallet setup](#wallet-setup).
>
> </details>

<h3 id="wallet-setup">2. Wallet setup</h3>

> **When to do this:** once, right after installing. Come back here when you want to change
> your wallet, RPC, or gas limit.
>
> The tool reads your wallet and RPC from the `.env` file. You created it in step 1 by
> copying [`.env.example`](.env.example). Run that copy command only during first-time
> setup, so an existing `.env` is not overwritten.
>
> Open `.env`, set these four values, and save the file:
>
> ```dotenv
> WALLET_KEY=0x<64-hex-character-private-key>
> RPC_URL=https://your-chain-rpc.example
> FEE_AUTOMATIC=true
> GAS_LIMIT=300000
> ```
>
> - `WALLET_KEY` is your wallet's private key. Replace the whole placeholder, including
>   `<` and `>`.
> - `RPC_URL` is the web address from your RPC provider.
> - `FEE_AUTOMATIC=true` lets the tool choose the gas fee for you.
> - `GAS_LIMIT` is the most gas the mint may use. `300000` is an example; choose a limit
>   suitable for the mint. The tool does not estimate gas during submission.
>
> **Keep your private key and `.env` private.** Anyone who has the key controls the wallet.

<h3 id="check">3. Check everything</h3>

> **When to do this:** before every mint, while you still have time to fix a problem.
>
> Run these commands from the `osnm-z` directory. They are the same in every terminal.
>
> This command checks your settings, wallet key, and RPC. It does not send a transaction:
>
> ```console
> uv run --frozen osnm-z doctor
> ```
>
> If you see `RPC is ready`, your wallet key and RPC work. If you see an error, read its
> message, correct `.env`, and run the command again.
>
> Then get your computer ready:
>
> - Keep your system clock synchronized and allow outgoing UDP port 123. The tool uses
>   internet time and warns you if it must follow your computer's clock instead.
> - Keep a laptop lid open. The tool asks the computer to stay awake during the countdown,
>   but it cannot stop sleep when the lid is closed.
> - Do not send other transactions from the same wallet while minting.

<h3 id="mint">4. Start the mint</h3>

> **When to do this:** a few minutes before the mint opens, so you have time to answer the
> questions. If the mint is already open, start now.
>
> ```console
> uv run --frozen osnm-z mint
> ```
>
> The tool asks you a few questions:
>
> 1. **Which collection?** Enter an OpenSea collection slug, collection or mint URL, or NFT
>    contract address. The slug is the collection's name in its OpenSea link.
> 2. **Which phase?** Choose a phase by its number. If the collection has only one, the tool
>    chooses it. `eligibility unknown` means the check did not complete; run the command
>    again.
> 3. **How many?** Enter the quantity, or press Enter for one NFT.
>
> After that, keep the tool running. It counts down to the opening, mints, and checks the
> receipt.
>
> Check the mint price that the tool shows. It sends nothing if the final price is higher,
> and warns you if OpenSea supplies no price to compare.
>
> Changed your mind? Type `q` at the phase or quantity question to cancel.

<h3 id="opening">5. Let the tool work</h3>

> **When this happens:** during the countdown. You do not need to press anything.
>
> Leave the terminal open. For a scheduled phase, the tool does this for you:
>
> | Time to opening | What the tool does |
> | ---: | --- |
> | 60 seconds | Starts preparing an allowlist mint. A public mint is prepared as soon as you enter the quantity. |
> | 45 seconds | Checks that the wallet can pay for the mint and gas, and warns you if it cannot. |
> | 10 seconds | Reads the wallet state one last time, and stops if the wallet still cannot pay. |
> | 2 seconds | Checks the RPC connection. |
> | 0 | Sends the mint. For an allowlist, it first gets the signed mint data from OpenSea. |
>
> Started with less than a minute left? The tool still works. It prepares right away and
> skips the waits that have already passed.
>
> Sometimes a creator moves the opening. For an allowlist, the tool checks the opening time
> every five minutes and again one minute before, and follows the new time. For a public
> mint, it stops without sending anything and tells you, so you can start it again.

<h3 id="result">6. Read the result</h3>

> **When to do this:** right after the mint is sent.
>
> The tool checks the receipt and prints the transaction hash, which is the ID of your
> transaction on the blockchain.
>
> - `Minted` means it worked, and the NFTs are in your wallet.
> - `mint transaction reverted` means the blockchain refused the mint. You received no NFT,
>   but the network still charged gas.
> - `Mint not confirmed` means the tool could not see the result in time. The mint may still
>   have worked. Check the printed transaction hash in a block explorer before running the
>   tool again, because a new run signs a new transaction and could mint twice.

<h3 id="settings">Configuration</h3>

> **When to use this:** only when you want to change how the tool behaves. The four values
> from [Wallet setup](#wallet-setup) are enough for a normal mint.
>
> The tool reads its settings from `.env`. Unknown and duplicate keys are rejected.
> [`.env.example`](.env.example) lists all supported settings. Times ending in `_MS` are in
> milliseconds, so `1000` is one second.
>
> **Wallet and transaction settings**
>
> | Setting | Default | Description |
> | --- | --- | --- |
> | `WALLET_KEY` | Required | One private key, optionally prefixed with `0x`. |
> | `RPC_URL` | Required | Endpoint for chain reads, submission, and receipt tracking. HTTPS is required except for HTTP loopback testing. |
> | `FEE_AUTOMATIC` | Required | `true` for automatic fees or `false` for manual fees. |
> | `GAS_LIMIT` | Required | Positive transaction gas limit; the example uses `300000`. |
> | `MAX_FEE_PER_GAS_GWEI` | Manual mode only | Positive maximum fee per gas, in gwei. |
> | `MAX_PRIORITY_FEE_PER_GAS_GWEI` | Manual mode only | Nonnegative priority fee, in gwei; must not exceed the maximum fee. |
> | `RPC_REQUEST_TIMEOUT_MS` | `10000` | RPC request timeout; 100–120000 ms. |
> | `PUBLIC_MINT_BROADCAST_OFFSET_MS` | `0` | Public submission lead time; 0–60000 ms. Positive values send early and can cause a revert if mined before the phase opens. |
> | `PENDING_TIMEOUT_SECONDS` | `20` | Receipt-tracking timeout; 1–86400 seconds. |
> | `RECEIPT_POLL_INTERVAL_MS` | `250` | Wait between receipt checks; 50–60000 ms. |
>
> Automatic fees apply a 1.25× multiplier for an active phase and 2.5× for a scheduled
> phase. Remove or comment out both manual fee settings when automatic fees are
> enabled. For manual fees, set `FEE_AUTOMATIC=false` and supply both fee values.
>
> **OpenSea request settings**
>
> | Setting | Default | Description |
> | --- | --- | --- |
> | `OPENSEA_REQUEST_TIMEOUT_MS` | `10000` | General request timeout; 100–120000 ms. |
> | `ELIGIBILITY_REQUEST_TIMEOUT_MS` | `5000` | Eligibility request timeout; 100–120000 ms. |
> | `OPENSEA_ACTION_REQUEST_TIMEOUT_MS` | `3000` | Mint action request timeout; 100–120000 ms. |
> | `OPENSEA_ATTEMPTS` | `6` | Request attempt limit; clamped to 6–10. |
> | `OPENSEA_RETRY_INTERVAL_MS` | `250` | Request retry interval; 50–30000 ms. |
> | `OPENSEA_CALLDATA_ATTEMPTS` | `15` | Private mint calldata attempt limit; clamped to 15–1000 and subject to timing and phase-expiry limits. It applies only after the first minute, so failed requests repeat for at least that long. |
>
> `OPENSEA_ATTEMPTS` and `OPENSEA_RETRY_INTERVAL_MS` also govern the first RPC connection,
> RPC wallet preparation, and public settings recovery. Preparing a scheduled allowlist
> mint and the last public settings check use a time window instead of the attempt limit.
> The first preparation of a public mint always uses the attempt limit. Final wallet
> refresh and endpoint warm-up have separate retry policies; these settings do not control
> how a transaction is sent.
>
> **Help and version**
>
> Show help or the version:
>
> ```console
> uv run --frozen osnm-z --help
> uv run --frozen osnm-z --version
> ```
