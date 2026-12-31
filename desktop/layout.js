// First Plasma login only. Keep the system tray and screen's stock panel.
(function () {
    var desk = desktops()[0], bar = panels()[0];
    if (!desk || !bar) return;
    var menu = bar.widgets("org.kde.plasma.kickoff")[0];
    var tasks = bar.widgets("org.kde.plasma.icontasks")[0];
    if (!menu || !tasks) return;
    bar.location = "bottom";
    bar.height = 48;
    menu.currentConfigGroup = ["General"];
    menu.writeConfig("icon", "vastgame");
    tasks.currentConfigGroup = ["General"];
    tasks.writeConfig("launchers", [
        "applications:vg-steam.desktop", "applications:org.kde.dolphin.desktop",
        "applications:vg-games.desktop", "applications:vg-mods.desktop",
        "applications:vg-downloads.desktop", "applications:vg-documents.desktop",
        "applications:org.kde.konsole.desktop"
    ]);
    desk.wallpaperPlugin = "org.kde.image";
    desk.currentConfigGroup = ["Wallpaper", "org.kde.image", "General"];
    desk.writeConfig("Image", "file:///usr/share/vastgame-desktop/Twilight.png");
    desk.currentConfigGroup = ["VastGame"];
    desk.writeConfig("LayoutVersion", "1");
    print("GEM-PLASMA-LAYOUT-1");
}());
