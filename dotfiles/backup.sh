#!/bin/bash
# Aktualizuje kopię zapasową konfiguracji powłoki i wypycha ją na GitHub.
# Kopiuje aktualne pliki z domu do dotfiles/, commituje i pushuje.
# Użycie:   bash ~/rpi/dotfiles/backup.sh
set -euo pipefail

DOTFILES_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd -- "$DOTFILES_DIR/.." && pwd)"
cd "$REPO_DIR"

echo "[*] Kopiowanie plików konfiguracyjnych..."
cp -a "$HOME/.zshrc"     dotfiles/zshrc
cp -a "$HOME/.gitconfig" dotfiles/gitconfig
cp -a "$HOME/.bashrc"    dotfiles/bashrc
cp -a "$HOME/.oh-my-zsh/themes/kali-like.zsh-theme" dotfiles/omz-themes/kali-like.zsh-theme
echo "    OK"

git add dotfiles

if git diff --cached --quiet; then
    echo "[i] Brak zmian w konfiguracji — kopia jest już aktualna, nic do zapisania."
    exit 0
fi

echo "[*] Zmiany do zapisania:"
git diff --cached --stat

git commit -q -m "dotfiles: aktualizacja kopii ($(date '+%Y-%m-%d %H:%M'))"
echo "[*] Wypychanie na GitHub..."
git push -q origin main
echo "[✔] Kopia zaktualizowana i wypchnięta."
