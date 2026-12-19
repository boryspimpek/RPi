#!/bin/bash
# Odtwarza konfigurację powłoki (zsh + oh-my-zsh + motyw + pluginy) z tej kopii.
# Użycie:   bash ~/rpi/dotfiles/restore.sh
# Jest bezpieczny do wielokrotnego uruchomienia — istniejące pliki najpierw
# kopiuje do *.bak-<data>, nic nie nadpisuje bez zachowania oryginału.
set -euo pipefail

DOTFILES_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
OMZ="$HOME/.oh-my-zsh"
STAMP="$(date +%Y%m%d-%H%M%S)"

backup_then_copy() {
    local src="$1" dst="$2"
    if [ -e "$dst" ] && ! cmp -s "$src" "$dst"; then
        cp -a "$dst" "$dst.bak-$STAMP"
        echo "  (zachowano poprzedni: $dst.bak-$STAMP)"
    fi
    cp -a "$src" "$dst"
    echo "  -> $dst"
}

echo "[*] 1/5 Czy zainstalowane jest zsh?"
command -v zsh >/dev/null || { echo "    Zainstaluj najpierw: sudo apt install zsh"; exit 1; }
echo "    OK ($(command -v zsh))"

echo "[*] 2/5 oh-my-zsh"
if [ ! -d "$OMZ" ]; then
    git clone --depth=1 https://github.com/ohmyzsh/ohmyzsh.git "$OMZ"
else
    echo "    już jest: $OMZ"
fi

echo "[*] 3/5 plugin zsh-autosuggestions"
PLUG="$OMZ/custom/plugins/zsh-autosuggestions"
if [ ! -d "$PLUG" ]; then
    git clone --depth=1 https://github.com/zsh-users/zsh-autosuggestions "$PLUG"
else
    echo "    już jest: $PLUG"
fi

echo "[*] 4/5 motyw kali-like (dodany ręcznie, nie ma go w oh-my-zsh)"
backup_then_copy "$DOTFILES_DIR/omz-themes/kali-like.zsh-theme" "$OMZ/themes/kali-like.zsh-theme"

echo "[*] 5/5 pliki konfiguracyjne"
backup_then_copy "$DOTFILES_DIR/zshrc"     "$HOME/.zshrc"
backup_then_copy "$DOTFILES_DIR/gitconfig" "$HOME/.gitconfig"
backup_then_copy "$DOTFILES_DIR/bashrc"    "$HOME/.bashrc"

echo
echo "[✔] Gotowe."
if [ "${SHELL:-}" != "$(command -v zsh)" ]; then
    echo "    Ustaw zsh jako domyślną powłokę:  chsh -s \"$(command -v zsh)\""
fi
echo "    Następnie otwórz nowy terminal albo:  exec zsh"
