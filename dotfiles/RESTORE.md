# Kopia zapasowa konfiguracji powłoki

Backup ustawień terminala na tym Raspberry Pi: zsh + oh-my-zsh, motyw i aliasy.
Dzięki temu, że repo jest wypchnięte na GitHub, masz kopię **poza** Pi — gdyby
karta SD padła, odtwarzasz wszystko jednym skryptem.

## Co tu jest

| Plik | Co to | Trafia do |
|------|-------|-----------|
| `zshrc` | główna konfiguracja zsh (aliasy, motyw, pluginy, `EDITOR=micro`) | `~/.zshrc` |
| `gitconfig` | ustawienia git (user) | `~/.gitconfig` |
| `bashrc` | konfiguracja basha | `~/.bashrc` |
| `omz-themes/kali-like.zsh-theme` | motyw wyglądu (dodany ręcznie — nie ma go w oh-my-zsh!) | `~/.oh-my-zsh/themes/` |
| `restore.sh` | skrypt odtwarzający wszystko | — |

Samego **oh-my-zsh** i pluginu **zsh-autosuggestions** nie trzymamy w kopii —
to repozytoria git, skrypt pobiera je na nowo:
- oh-my-zsh: <https://github.com/ohmyzsh/ohmyzsh>
- zsh-autosuggestions: <https://github.com/zsh-users/zsh-autosuggestions>

## Odtworzenie na czystym systemie

```bash
# 1. zsh (jeśli brak)
sudo apt install zsh git

# 2. pobierz to repo (jeśli jeszcze go nie ma)
git clone git@github.com:boryspimpek/RPi.git ~/rpi

# 3. uruchom skrypt
bash ~/rpi/dotfiles/restore.sh

# 4. ustaw zsh jako domyślną powłokę i przeładuj
chsh -s "$(command -v zsh)"
exec zsh
```

Skrypt jest bezpieczny do ponownego uruchomienia: jeśli jakiś plik już istnieje
i różni się od kopii, najpierw zapisuje go jako `*.bak-<data>`, więc niczego nie
traci.

## Aktualizacja kopii (gdy coś zmienisz w konfiguracji)

```bash
cd ~/rpi
cp ~/.zshrc     dotfiles/zshrc
cp ~/.gitconfig dotfiles/gitconfig
cp ~/.bashrc    dotfiles/bashrc
cp ~/.oh-my-zsh/themes/kali-like.zsh-theme dotfiles/omz-themes/
git add dotfiles && git commit -m "dotfiles: aktualizacja kopii" && git push
```

> Uwaga: w tej kopii **celowo nie ma** historii poleceń (`~/.zsh_history`) ani
> żadnych plików z sekretami — trafiają tu tylko bezpieczne pliki konfiguracyjne.
