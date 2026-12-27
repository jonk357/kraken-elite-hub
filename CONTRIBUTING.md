# Contributing to Hardware Hub

Thanks for checking out Hardware Hub and considering a contribution. This is an unofficial Linux project built and tested on a single machine, so real-world feedback and focused fixes from other setups make a big difference.

If you plan to run Hardware Hub on hardware other than the tested setup, please read the README's hardware risk warning and known limitations first.

## Where help is most useful

- **Testing on other Kraken models and firmware revisions** — currently tested only on the NZXT Kraken Elite (2023), USB `1e71:300c`, firmware `2.01`.
- **Testing on other motherboards and Linux distributions** — currently tested only on Arch Linux with a Gigabyte Z790 AORUS MASTER X (`it8689` / `it87952`), an Intel CPU (`coretemp`), and an NVIDIA GeForce RTX 3090.
- **Bug reports with logs** — clear reports of what happened, what hardware and distro you used, and relevant logs (with serial numbers removed).

Small bug fixes, test improvements, and documentation fixes are also welcome. If you are thinking about a bigger change, opening an issue first saves everyone time.

## How to contribute

1. **Fork** `https://github.com/jonk357/kraken-elite-hub` on GitHub.
2. **Clone** your fork and create a branch:

   ```bash
   git clone https://github.com/<your-username>/kraken-elite-hub.git
   cd kraken-elite-hub
   git checkout -b short-description
   ```

3. **Make your change.** Keep pull requests focused on one fix or improvement so they are easy to review.
4. **Run the tests** before opening a pull request (see below).
5. **Commit and push** your branch to your fork, then **open a pull request** on GitHub.

## Running the tests

Run `./install_local.sh` to create `.venv` with the pinned requirements (see the README for full setup), then run:

```bash
.venv/bin/python -m pytest tests
```

The tests use stand-ins for the fans, chips, and pump and keep their own list of held fans. They are not fully sealed off from your machine, so run them from a checkout, as your regular user, and **never while Hardware Hub is running**.

## Rules

- **License:** Contributions are licensed under **GPL-3.0-or-later** (see `LICENSE`). Existing third-party notices are in `THIRD_PARTY_NOTICES.md`.
- **No vendor assets or proprietary code:** Never add NZXT fonts, images, animations, firmware, or CAM code. Hardware Hub does not ship fonts or animations for the pump display.
- **Strip serial numbers:** Remove device serial numbers from any USB capture, log, screenshot, or test fixture before posting or committing it.
- **State tested hardware for device commands:** If a change sends new commands to a device, say which hardware (model, firmware, and motherboard/GPU if relevant) you tested it on.
- **Be kind:** Keep discussions respectful and focused on the work. Please follow the [Contributor Covenant](https://www.contributor-covenant.org/) as a baseline for behavior.

## Security issues

Do **not** open a public issue for a security vulnerability. Report it privately through the **Security** tab on GitHub using **Report a vulnerability**.
