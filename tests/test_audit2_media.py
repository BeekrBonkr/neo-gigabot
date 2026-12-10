"""Audit 2 (2026-12-03), area MED: music, playlists, image paths, fun commands
and the personal app. Tests marked xfail(strict=True) demonstrate a finding
and start passing once it is fixed; the rest cover behavior that had no test."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

import discord
import pytest
import yarl
from discord import app_commands
from PIL import Image

from cogs import music as music_mod
from cogs.fun import Fun, TicTacToeView, TriviaView
from cogs.image_menu import parse_field
from cogs.music import Music, PlaylistGroup, PlaylistPickerView, Track
from utils import imaging
from utils import image_animate as an
from utils import playlists as store
from utils.embeds import EmbedManager
from utils.imaging import ImageToolkit, load_frames


# ---------- fakes ----------

class Embeds(EmbedManager):
    """The real embed builders, with the *_interaction senders recorded."""

    def __init__(self) -> None:
        super().__init__(None)
        self.sent: list[tuple[str, str, str]] = []

    async def _record(self, kind, interaction, title, description, **_):
        self.sent.append((kind, title, description))

    async def error_interaction(self, interaction, title, description, **kw):
        await self._record("error", interaction, title, description)

    async def success_interaction(self, interaction, title, description, **kw):
        await self._record("success", interaction, title, description)

    async def info_interaction(self, interaction, title, description, **kw):
        await self._record("info", interaction, title, description)

    async def warning_interaction(self, interaction, title, description, **kw):
        await self._record("warning", interaction, title, description)


class Response:
    def __init__(self, log: list) -> None:
        self.log = log
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, **kw):
        self.log.append(("defer", kw))
        self._done = True

    async def send_message(self, *a, **kw):
        self.log.append(("send_message", kw))
        self._done = True

    async def edit_message(self, **kw):
        self.log.append(("edit_message", kw))
        self._done = True


def make_interaction(user_id: int = 1, *, guild=None, log=None):
    log = [] if log is None else log
    followups: list[dict] = []

    async def followup_send(*a, **kw):
        followups.append(kw)

    async def original_response():
        return SimpleNamespace(edit=None)

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=user_id, mention=f"<@{user_id}>", display_name=f"u{user_id}"),
        guild=guild, guild_id=getattr(guild, "id", None), channel=SimpleNamespace(id=5), channel_id=5,
        response=Response(log), followup=SimpleNamespace(send=followup_send),
        original_response=original_response, is_guild_integration=lambda: guild is not None,
    )
    interaction.log, interaction.followups = log, followups
    return interaction


def music_cog(storage=None) -> Music:
    cog = Music.__new__(Music)
    cog.bot = SimpleNamespace(embeds=Embeds(), storage_path=storage, user=SimpleNamespace(name="Bot"))
    cog.guild_states = {}
    return cog


def gif(edge: int, frames: int) -> bytes:
    base = Image.new("P", (edge, edge), 0)
    pictures = []
    for index in range(frames):
        picture = base.copy()
        picture.putpixel((index % edge, 0), 1 + index % 200)
        pictures.append(picture)
    out = io.BytesIO()
    pictures[0].save(out, format="GIF", save_all=True, append_images=pictures[1:], duration=50, loop=0)
    return out.getvalue()


# ---------- playlists: ownership (coverage) ----------

def test_playlist_commands_only_ever_touch_the_callers_own_playlists(storage):
    store.create_playlist(storage, 1, "mine")
    cog = music_cog(storage)
    group = PlaylistGroup(cog)

    async def allowed(_interaction):
        return True, None

    cog.ensure_bot_channel_allowed = allowed

    async def go():
        other = make_interaction(2)
        await PlaylistGroup.delete.callback(group, other, "mine")
        await PlaylistGroup.rename.callback(group, make_interaction(2), "mine", "stolen")
        await PlaylistGroup.set_description.callback(group, make_interaction(2), "mine", "pwned")
        await PlaylistGroup.status.callback(group, make_interaction(2), "mine", app_commands.Choice(name="private", value="private"))

    asyncio.run(go())
    assert [kind for kind, *_ in cog.bot.embeds.sent] == ["error"] * 4
    kept = store.get_playlist(storage, 1, "mine")
    assert kept is not None and kept["description"] == "" and kept["status"] == "public"


def test_someone_elses_private_playlist_cannot_be_viewed_or_liked(storage):
    store.create_playlist(storage, 1, "secret")
    store.set_status(storage, 1, "secret", "private")
    cog = music_cog(storage)
    group = PlaylistGroup(cog)

    async def allowed(_interaction):
        return True, None

    cog.ensure_bot_channel_allowed = allowed
    owner = SimpleNamespace(id=1, mention="<@1>")

    async def go():
        await PlaylistGroup.view.callback(group, make_interaction(2), "secret", owner)
        await PlaylistGroup.like.callback(group, make_interaction(2), owner, "secret")

    asyncio.run(go())
    assert [(kind, desc) for kind, _, desc in cog.bot.embeds.sent] == [
        ("error", "That playlist is private."), ("error", "That playlist is private.")]
    assert store.get_playlist(storage, 1, "secret")["likes"] == []


# ---------- music ----------

def test_music_commands_in_the_bots_dms_refuse_instead_of_crashing():
    # utils/user_app.gate lets every command through in the bot's DMs, and the
    # subcommands' @guild_only() is not sent to Discord nor checked locally.
    cog = music_cog()
    interaction = make_interaction(1, guild=None)
    allowed, reason = asyncio.run(cog.ensure_music_allowed(interaction))
    assert allowed is False and reason


def test_stream_refresh_refuses_a_url_off_the_allow_list(monkeypatch):
    asked: list[str] = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            asked.append(url)
            return {"url": "http://127.0.0.1:8080/internal"}

    monkeypatch.setattr(music_mod.yt_dlp, "YoutubeDL", FakeYDL)

    async def go():
        cog = music_cog()
        cog._extraction_semaphore = asyncio.Semaphore(1)
        track = Track(title="x", webpage_url="http://127.0.0.1:8080/internal")
        with pytest.raises(RuntimeError):
            await cog.refresh_stream_url(track)

    asyncio.run(go())
    assert asked == []
    assert "allowed_extractors" in music_mod.YTDL_OPTIONS
    assert not music_mod.is_allowed_media_url("http://youtube.com:6379/x")


def test_media_links_must_be_https_on_the_standard_port():
    allowed = music_mod.is_allowed_media_url
    assert allowed("https://www.youtube.com/watch?v=x") and allowed("https://soundcloud.com:443/a/b")
    for url in ("http://www.youtube.com/watch?v=x", "https://youtube.com:8443/x", "https://youtube.com:abc/x",
                "https://youtube.com.evil.test/x", "ftp://youtube.com/x"):
        assert not allowed(url), url


def test_music_search_title_fits_discords_limit():
    cog = music_cog()

    async def allowed(_interaction):
        return True, None

    async def search(query, **kw):
        return [Track(title="t", webpage_url="https://youtube.com/watch?v=t")]

    cog.ensure_music_allowed = allowed
    cog.search_tracks = search

    async def go():
        interaction = make_interaction(1)
        await Music.search.callback(cog, interaction, "q" * music_mod.MAX_QUERY_LENGTH)
        return interaction.followups[0]["embed"]

    embed = asyncio.run(go())
    assert len(embed.title) <= 256


def test_playlist_add_failure_summary_fits_discords_limit(storage):
    store.create_playlist(storage, 1, "mine")
    cog = music_cog(storage)
    group = PlaylistGroup(cog)

    async def allowed(_interaction):
        return True, None

    async def extract(query, **kw):
        raise RuntimeError("That query is too long.")

    cog.ensure_bot_channel_allowed = allowed
    cog.extract_track = extract

    async def go():
        interaction = make_interaction(1)
        await PlaylistGroup.add.callback(group, interaction, "mine", ",".join(["x" * 500] * 10))
        return interaction.followups[-1]["embed"]

    embed = asyncio.run(go())
    assert len(embed.description) <= 4096


def test_liked_playlist_picker_stays_within_25_options():
    async def go():
        entries = [(i, {"display_name": f"p{i}", "name": f"p{i}", "songs": []}) for i in range(30)]
        view = PlaylistPickerView(cog=music_cog(), viewer_id=1, entries=entries)
        return view.children[0]

    select = asyncio.run(go())
    assert len(select.options) <= 25


def test_liked_playlist_picker_pages_through_every_playlist_and_fits_its_embed():
    async def go():
        entries = [(i, {"display_name": f"p{i}", "name": f"p{i}", "songs": []}) for i in range(60)]
        lines = [f"**p{i}** " + "x" * 400 for i in range(60)]
        view = PlaylistPickerView(cog=music_cog(), viewer_id=1, entries=entries, lines=lines, title="Liked")
        seen = [option.value for option in view.select.options]
        assert len(view.build_embed().description) <= 4096
        interaction = make_interaction(1)
        await view._next(interaction)
        seen += [option.value for option in view.select.options]
        await view._next(interaction)
        seen += [option.value for option in view.select.options]
        assert view.next_button.disabled and not view.previous_button.disabled
        return seen

    seen = asyncio.run(go())
    assert seen == [str(i) for i in range(60)]


def test_queue_edits_require_being_in_voice():
    cog = music_cog()
    seen: list[bool] = []

    async def allowed(_interaction, *, require_voice=False):
        seen.append(require_voice)
        return False, "stop here"

    cog.ensure_music_allowed = allowed

    async def go():
        await Music.remove.callback(cog, make_interaction(1), 1)
        await Music.move.callback(cog, make_interaction(1), 1, 2)
        await Music.loop.callback(cog, make_interaction(1), app_commands.Choice(name="Off", value="off"))

    asyncio.run(go())
    assert seen == [True, True, True]


def test_every_embed_is_cut_to_discords_limits():
    from utils.embeds import fit_embed

    manager = EmbedManager(None)
    embed = manager.create(
        title="t" * 300, description="d" * 5000, footer="f" * 3000, author_name="a" * 300,
        fields=[manager.field("n" * 300, "v" * 2000) for _ in range(30)],
    )
    assert len(embed.title) <= 256 and len(embed.description) <= 4096 and len(embed.footer.text) <= 2048
    assert len(embed.author.name) <= 256 and 1 <= len(embed.fields) <= 25
    assert all(len(f.name) <= 256 and len(f.value) <= 1024 for f in embed.fields)
    assert len(embed) <= 6000
    handmade = fit_embed(discord.Embed(title="x" * 400, description="y" * 4000))
    assert len(handmade.title) == 256 and handmade.title.endswith("…")


# ---------- images ----------

def test_togif_with_six_animations_stays_within_one_pixel_budget(monkeypatch):
    # MED-1 / F-81. Shrunk so the test is quick: the real budget is 64 MP, so
    # six videos in /animate togif used to hold about 384 MP (1.5 GiB as RGBA)
    # in one job. Commands that take several inputs load them with
    # load_inputs, which shares one budget between them.
    monkeypatch.setattr(imaging, "MAX_TOTAL_PIXELS", 200 * 200 * 8 * 2)
    data = gif(200, 8)
    alone = [load_frames(data, "x.gif", max_edge=an.GIF_MAX_EDGE) for _ in range(6)]
    for picture in alone:  # each one on its own is inside the budget
        assert sum(f.width * f.height for f in picture.frames) <= imaging.MAX_TOTAL_PIXELS
    assert sum(f.width * f.height for picture in alone for f in picture.frames) > imaging.MAX_TOTAL_PIXELS
    pictures = imaging.load_inputs([data] * 6, max_edge=an.GIF_MAX_EDGE)
    held = sum(f.width * f.height for picture in pictures for f in picture.frames)
    assert held <= imaging.MAX_TOTAL_PIXELS
    assert all(len(picture.frames) == 8 for picture in pictures)


def test_commands_with_several_inputs_share_one_pixel_budget():
    import inspect

    from cogs import image_animate, image_edit

    for source in (inspect.getsource(image_animate.ImageAnimate.togif.callback),
                   inspect.getsource(image_animate.ImageAnimate.datamosh.callback),
                   inspect.getsource(image_edit.ImageEdit.collage.callback)):
        assert "load_inputs(" in source


def test_a_large_still_is_shrunk_to_its_share_of_the_budget(monkeypatch):
    monkeypatch.setattr(imaging, "MAX_TOTAL_PIXELS", 400 * 400 * 2)
    out = io.BytesIO()
    Image.new("RGB", (600, 600), (1, 2, 3)).save(out, "PNG")
    first, second = imaging.load_inputs([out.getvalue()] * 2)
    assert first.frames[0].width * first.frames[0].height <= 400 * 400


def test_quote_image_is_drawn_off_the_event_loop():
    from pathlib import Path

    from cogs.images import Images
    from utils.richtext import RichText

    calls: list[str] = []

    async def run_cpu_bound(func, **kw):
        calls.append("cpu")
        return func()

    async def prepare_text(text, guild=None):
        return RichText(text, {})

    avatar = io.BytesIO()
    Image.new("RGBA", (64, 64), (200, 0, 0, 255)).save(avatar, "PNG")

    async def read():
        return avatar.getvalue()

    images = Images.__new__(Images)
    root = Path(imaging.__file__).resolve().parents[1]
    images.bot = SimpleNamespace(image_tools=SimpleNamespace(run_cpu_bound=run_cpu_bound, prepare_text=prepare_text), project_root=root)
    images.assets_dir = root / "assets" / "images"
    message = SimpleNamespace(
        content="hello there", guild=None,
        author=SimpleNamespace(display_name="A", display_avatar=SimpleNamespace(replace=lambda size: SimpleNamespace(read=read))),
    )
    data, name = asyncio.run(images.build_quote_image(message, "minimal"))
    assert name == "quote.png" and data
    assert calls


def test_image_fetch_requires_https_and_no_redirects():
    gets: list[dict] = []

    class Resp:
        content_length = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        @property
        def content(self):
            async def chunks(size):
                yield b"x"
            return SimpleNamespace(iter_chunked=chunks)

    def get(url, **kw):
        gets.append(kw)
        return Resp()

    toolkit = ImageToolkit(SimpleNamespace(http_session=SimpleNamespace(get=get)))
    asyncio.run(toolkit.fetch_bytes_from_url("https://cdn.discordapp.com/a.png"))
    assert gets[-1].get("allow_redirects") is False
    with pytest.raises(ValueError):
        asyncio.run(toolkit.fetch_bytes_from_url("http://cdn.discordapp.com/a.png"))


def test_image_fetch_refuses_a_redirect():
    class Redirect:
        status = 302
        content_length = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

    toolkit = ImageToolkit(SimpleNamespace(http_session=SimpleNamespace(get=lambda url, **kw: Redirect())))
    with pytest.raises(ValueError):
        asyncio.run(toolkit.fetch_bytes_from_url("https://cdn.discordapp.com/a.png"))
    with pytest.raises(ValueError):
        asyncio.run(toolkit.fetch_bytes_from_url("https://cdn.discordapp.com:8443/a.png"))


def test_image_fetch_refuses_hosts_off_the_discord_allow_list():
    toolkit = ImageToolkit(SimpleNamespace(http_session=None))
    for url in ("https://127.0.0.1/a.png", "file:///etc/passwd", "https://cdn.discordapp.com.evil.test/a.png",
                "https://images-ext-1.discordapp.net.evil.test/a.png"):
        with pytest.raises(ValueError):
            asyncio.run(toolkit.fetch_bytes_from_url(url))


async def _rotate(interaction: discord.Interaction, angle: float) -> None: ...


def test_edit_image_form_rejects_infinity():
    parameter = app_commands.Command(name="rotate", description="d", callback=_rotate).parameters[0]
    assert parse_field(parameter, "12.5") == 12.5
    with pytest.raises(ValueError):
        parse_field(parameter, "nan")
    with pytest.raises(ValueError):
        parse_field(parameter, "inf")
    with pytest.raises(ValueError):
        parse_field(parameter, "-Infinity")


def test_library_errors_reach_the_log_not_the_person(caplog):
    toolkit = ImageToolkit(SimpleNamespace())
    try:
        Image.new("RGB", (1, 1)).convert("no such mode")  # Pillow's own ValueError
    except ValueError as exc:
        library = exc
    try:
        raise ValueError("That picture has no frames.")
    except ValueError as exc:
        ours = exc
    assert toolkit.user_error_message(ours) == "That picture has no frames."
    shown = toolkit.user_error_message(library)
    assert shown == "Something went wrong while processing that image."
    assert "Unexpected image-command error" in caplog.text


# ---------- fun ----------

def test_trivia_tells_long_answers_apart_by_position_not_by_label():
    # two answers that share their first 80 characters
    right, wrong = "a" * 90 + "right", "a" * 90 + "wrong"
    edits: list[dict] = []

    async def go():
        view = TriviaView(cog=None, author_id=1, correct_answer=right, options=[wrong, right])
        embed = discord.Embed(title="Trivia")

        async def edit_message(**kw):
            edits.append(kw)

        press = SimpleNamespace(message=SimpleNamespace(embeds=[embed]), response=SimpleNamespace(edit_message=edit_message))
        await view.finish(press, 0)
        return view, embed

    view, embed = asyncio.run(go())
    assert embed.fields[-1].value.startswith("❌")
    assert view.children[1].style == discord.ButtonStyle.success
    assert view.children[0].style == discord.ButtonStyle.danger

def test_tictactoe_ignores_presses_while_the_bot_is_thinking(monkeypatch):
    # F-25. The bot plays the last open square, so it never takes 1 or 2 and
    # the player's queued presses all count, each after a bot turn.
    from cogs import fun as fun_mod

    monkeypatch.setattr(fun_mod.random, "choice", lambda squares: squares[-1])
    monkeypatch.setattr(TicTacToeView, "BOT_THINK_SECONDS", 0.2)

    async def go():
        view = TicTacToeView(author_id=1)
        at_result: list[list] = []

        class R(Response):
            async def edit_message(self, **kw):
                if kw.get("content"):
                    at_result.append(list(view.board))

        def press():
            return SimpleNamespace(response=R([]))

        tasks = []
        for position in (0, 1, 2):
            tasks.append(asyncio.ensure_future(view.handle_move(press(), position)))
            await asyncio.sleep(0.05)
        await asyncio.gather(*tasks, return_exceptions=True)
        return at_result

    at_result = asyncio.run(go())
    # three in a row needs at least two bot turns in between
    assert at_result and at_result[0].count(TicTacToeView.BOT_EMOJI) >= 2


def test_tictactoe_greys_out_the_board_during_the_bots_turn(monkeypatch):
    monkeypatch.setattr(TicTacToeView, "BOT_THINK_SECONDS", 0)
    shown: list[list[bool]] = []

    async def go():
        view = TicTacToeView(author_id=1)

        class R(Response):
            async def edit_message(self, **kw):
                shown.append([item.disabled for item in view.children])

        await view.handle_move(SimpleNamespace(response=R([])), 4)
        return view

    view = asyncio.run(go())
    assert shown and all(shown[0])  # every square locked while the bot thinks
    assert sum(not item.disabled for item in view.children) == 7  # open again afterwards


def test_catfact_acknowledges_before_calling_the_api():
    fun = Fun.__new__(Fun)
    order: list[str] = []

    async def gate(interaction, name):
        return True

    async def fetch(url):
        order.append("fetch")
        return {"fact": "cats"}

    fun.bot = SimpleNamespace(ensure_command_allowed=gate, embeds=Embeds())
    fun._fetch_json = fetch
    interaction = make_interaction(1)

    async def defer(**kw):
        order.append("defer")
        interaction.response._done = True

    interaction.response.defer = defer
    asyncio.run(Fun.catfact.callback(fun, interaction))
    assert order[0] == "defer"


@pytest.mark.parametrize("name", ["fact", "joke", "trivia"])
def test_other_api_commands_acknowledge_before_calling_the_api(name):
    fun = Fun.__new__(Fun)
    order: list[str] = []

    async def gate(interaction, command):
        return True

    async def fetch(url):
        order.append("fetch")
        return None  # the API is down: the error is a follow-up

    fun.bot = SimpleNamespace(ensure_command_allowed=gate, embeds=Embeds())
    fun._fetch_json = fetch
    interaction = make_interaction(1)

    async def defer(**kw):
        order.append("defer")
        interaction.response._done = True

    interaction.response.defer = defer
    asyncio.run(getattr(Fun, name).callback(fun, interaction))
    assert order[:2] == ["defer", "fetch"]


def test_image_snark_comes_after_the_defer():
    order: list[str] = []
    toolkit = ImageToolkit(SimpleNamespace())

    async def allowed(interaction, name):
        return True

    async def defer(interaction):
        order.append("defer")

    async def heavy(interaction, name):
        order.append("snark")

    async def source(*a, **kw):
        raise ValueError("stop here")

    async def send_error(*a, **kw):
        order.append("error")

    toolkit.ensure_command_allowed, toolkit.defer, toolkit.note_heavy_command = allowed, defer, heavy
    toolkit.get_source_image, toolkit.send_error = source, send_error
    asyncio.run(toolkit.run_image_command(make_interaction(1), "swirl", "Swirled", lambda *a: None))
    assert order == ["defer", "snark", "error"]


def test_trivia_buttons_fit_and_timeout_survives_a_deleted_message():
    async def go():
        long = "a" * 120
        view = TriviaView(cog=None, author_id=1, correct_answer=long, options=[long, "b", "c", "d"])
        assert all(len(item.label) <= 80 for item in view.children)

        async def edit(**kw):
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")

        view.message = SimpleNamespace(embeds=[], edit=edit)
        await view.on_timeout()

    asyncio.run(go())


def test_reddit_listing_path_stays_under_r():
    # F-58: a name that is not a subreddit name is refused before any URL is built.
    fun = Fun.__new__(Fun)
    urls: list[str] = []

    async def fetch(url, *, headers=None):
        urls.append(url)
        return 404, None

    fun.bot = SimpleNamespace(config=SimpleNamespace(reddit_api_enabled=False, reddit_user_agent=""))
    fun._fetch_json_with_status = fetch
    for bad in ("a/../../api/v1/me", "..", "a", "x" * 22, "aww?x=1", "a%2F.."):
        with pytest.raises(RuntimeError):
            asyncio.run(fun._fetch_reddit_listing(bad))
    assert urls == []
    asyncio.run(fun._fetch_reddit_listing("Aww_2"))
    assert yarl.URL(urls[-1]).path == "/r/Aww_2/hot.json"


def test_reddit_command_refuses_a_bad_name_privately():
    fun = Fun.__new__(Fun)
    flows: list[str] = []

    async def gate(interaction, name):
        return True

    async def flow(interaction, name):
        flows.append(name)

    fun.bot = SimpleNamespace(ensure_command_allowed=gate, embeds=Embeds())
    fun._reddit_flow = flow
    asyncio.run(Fun.reddit_command.callback(fun, make_interaction(1), "r/../../api"))
    asyncio.run(Fun.reddit_command.callback(fun, make_interaction(1), "r/aww"))
    assert flows == ["aww"] and fun.bot.embeds.sent[0][0] == "error"


def test_music_admin_settings_live_on_the_settings_page_not_in_music():
    from cogs.settings import SettingsDashboardView

    names = {command.name for command in Music.__cog_app_commands__}
    assert not names & {"musicdj", "musicdjrole", "musicdefaultvolume", "autoplay", "resetq"} and "clear" in names
    view = SettingsDashboardView(SimpleNamespace(storage_path=None), 1, 1, "music")
    view._build_music_items({"music_autoplay": True})
    labels = [getattr(item, "label", "") or "" for item in view.children]
    assert "Autoplay: On" in labels and any(label.startswith("DJ Mode") for label in labels)
    assert any(label.startswith("Default Volume") for label in labels) and any(label.startswith("DJ Role Name") for label in labels)


def test_music_clear_is_for_whoever_may_stop_the_music():
    cog = music_cog()
    seen: list[bool] = []

    async def refused(_interaction, *, require_voice=False):
        seen.append(require_voice)
        return False, "You need to be in the voice channel."

    cog.ensure_music_allowed = refused
    member = make_interaction(1, guild=SimpleNamespace(id=9, voice_client=None))
    member.user.guild_permissions = SimpleNamespace(manage_guild=False)
    asyncio.run(Music.clear.callback(cog, member))
    assert seen == [True] and cog.bot.embeds.sent[-1][0] == "error"


def test_playlist_delete_asks_first_and_only_deletes_on_confirm(storage):
    from cogs.music import PlaylistDeleteConfirmView

    store.create_playlist(storage, 1, "mine")
    cog = music_cog(storage)
    group = PlaylistGroup(cog)

    async def allowed(_interaction):
        return True, None

    cog.ensure_bot_channel_allowed = allowed

    async def go():
        interaction = make_interaction(1)
        await PlaylistGroup.delete.callback(group, interaction, "mine")
        sent = interaction.log[-1]
        assert sent[0] == "send_message" and sent[1]["ephemeral"] is True
        view = sent[1]["view"]
        assert isinstance(view, PlaylistDeleteConfirmView)
        assert store.get_playlist(storage, 1, "mine") is not None  # nothing yet
        await view.cancel.callback(make_interaction(1))
        assert store.get_playlist(storage, 1, "mine") is not None

        again = make_interaction(1)
        await PlaylistGroup.delete.callback(group, again, "mine")
        view = again.log[-1][1]["view"]
        await view.confirm.callback(make_interaction(1))
        assert store.get_playlist(storage, 1, "mine") is None

    asyncio.run(go())


def test_an_error_after_a_public_defer_replaces_the_thinking_message_privately():
    log: list = []

    async def delete():
        log.append("delete")

    async def followup_send(**kw):
        log.append(("followup", kw.get("ephemeral")))

    interaction = SimpleNamespace(delete_original_response=delete, followup=SimpleNamespace(send=followup_send))
    asyncio.run(EmbedManager(None).error_after_public_defer(interaction, "Failed", "Because."))
    assert log == ["delete", ("followup", True)]


def test_image_errors_after_the_public_defer_are_private():
    log: list = []
    interaction = make_interaction(1)

    async def delete():
        log.append("delete")

    interaction.delete_original_response = delete
    embeds = Embeds()
    toolkit = ImageToolkit(SimpleNamespace(embeds=embeds))

    async def allowed(interaction, name):
        return True

    async def source(*a, **kw):
        raise ValueError("No recent image was found.")

    toolkit.ensure_command_allowed, toolkit.get_source_image = allowed, source
    asyncio.run(toolkit.run_image_command(interaction, "invert", "Inverted", lambda *a: None))
    assert log == ["delete"] and interaction.followups[-1]["ephemeral"] is True


def test_music_play_errors_are_private():
    cog = music_cog()
    log: list = []

    async def fail(*a, **kw):
        raise RuntimeError("You need to join a voice channel first.")

    cog.resolve_and_queue = fail
    interaction = make_interaction(1)

    async def delete():
        log.append("delete")

    interaction.delete_original_response = delete
    asyncio.run(Music.play.callback(cog, interaction, "song"))
    assert log == ["delete"] and interaction.followups[-1]["ephemeral"] is True


def test_a_refused_embedded_image_gets_a_plain_message_not_a_bug_report():
    """Discord's copy of a GIPHY link answered 401 on live (2026-12-08): the person sees what to do, and it isn't
    logged as an unexpected error."""
    class Refused:
        status = 401
        content_length = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    toolkit = ImageToolkit(SimpleNamespace(http_session=SimpleNamespace(get=lambda url, **kw: Refused())))
    with pytest.raises(ValueError) as caught:
        asyncio.run(toolkit.fetch_bytes_from_url("https://images-ext-1.discordapp.net/external/abc/https/media3.giphy.com/media/x/giphy.gif"))
    assert "attach it" in str(caught.value)
    assert toolkit.user_error_message(caught.value) == str(caught.value)
