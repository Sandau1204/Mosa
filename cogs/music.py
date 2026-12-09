import discord
import yt_dlp # Thư viện bóc tách dữ liệu từ YouTube
import asyncio # Xử lý đa luồng, đếm giờ, chạy ngầm
import json # Xử lý đọc/ghi file cấu hình
import os
import re # Biểu thức chính quy kiểm tra định dạng URL
import time # Xử lý tính toán thời gian tua nhạc
import random # Hỗ trợ tính năng xáo trộn (shuffle)
from typing import Any, cast # Hỗ trợ ép kiểu dữ liệu để lừa trình kiểm tra mã Pylance
from discord import app_commands # Xây dựng lệnh gạch chéo (/play, /stop)
from discord.ext import commands, tasks # Tasks dùng để chạy vòng lặp đồng bộ với Web
from discord.ui import Button, View, Select # Xây dựng giao diện nút bấm và menu dropdown
from dotenv import load_dotenv

# ====================================================
# 1. CẤU HÌNH & HẰNG SỐ
# ====================================================
load_dotenv()

PROXY_URL = os.getenv("PROXY_URL")
DATA_FOLDER = os.getenv("DATA_FOLDER", "data")
QUEUE_FILE = os.path.join(DATA_FOLDER, "saved_queues.json")
PLAYLIST_FILE = os.path.join(DATA_FOLDER, "playlists.json")
SETTINGS_FILE = os.path.join(DATA_FOLDER, "server_settings.json")
SEARCH_LIMIT = 5

# --- BỘ LỌC ÂM THANH (FFMPEG AUDIO FILTERS) ---
# Dùng để thay đổi chất âm của bài hát (Bassboost, Nightcore...)
FFMPEG_FILTERS = {
    "Off": None,
    "Bassboost": "bass=g=20,dynaudnorm:f=200",
    "Nightcore": "asetrate=48000*1.25,aresample=48000,bass=g=5",
    "Vaporwave": "aresample=48000,asetrate=48000*0.8",
    "8D": "apulsator=hz=0.125",
    "Pop": "equalizer=f=1000:t=q:w=1:g=2,equalizer=f=100:t=q:w=2:g=-5",
    "Soft": "lowpass=f=500",
    "Treble": "treble=g=5"
}

# --- CẤU HÌNH BÓC TÁCH YOUTUBE (YT-DLP) ---
YDL_OPTIONS = {
    'format': 'bestaudio/best', # Luôn ưu tiên lấy âm thanh chất lượng tốt nhất
    'noplaylist': False,
    'extract_flat': 'in_playlist', # Chỉ quét tên bài trong playlist cho nhanh, không tải toàn bộ thông tin
    'quiet': True,
    'no_warnings': True,
    'default_search': 'auto',
    'source_address': '0.0.0.0',
    #'cookiefile': 'cookies.txt',
    'nocheckcertificate': True,
    'cachedir': False,
}

#if PROXY_URL:
#    YDL_OPTIONS['proxy'] = PROXY_URL
#    print(f"🌐 Đã kích hoạt proxy cho trình phát nhạc")

# --- CẤU HÌNH FFMPEG ---
FFMPEG_OPTIONS = {
    # Tự động kết nối lại nếu YouTube ngắt luồng tải giữa chừng
    'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5',
    'options': '-vn' # -vn = "Video None", bỏ qua hình ảnh để tiết kiệm mạng và tránh giật lag
}

def is_url(string):
    """Hàm kiểm tra xem chuỗi người dùng nhập vào có phải URL hay không"""
    regex = r"http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+"
    return re.match(regex, string) is not None

# ====================================================
# 2. GIAO DIỆN TƯƠNG TÁC TRÊN DISCORD (UI COMPONENTS)
# ====================================================

class SongSelect(discord.ui.Select):
    """Menu thả xuống để chọn bài hát sau khi gõ lệnh tìm kiếm"""
    def __init__(self, cog, interaction, songs_list):
        self.cog = cog; self.origin_interaction = interaction; self.songs_list = songs_list
        options = []
        for index, song in enumerate(songs_list):
            label = f"{index + 1}. {song['title'][:90]}"
            options.append(discord.SelectOption(label=label, value=str(index)))
        super().__init__(placeholder=f"🔻 Tìm thấy {len(songs_list)} bài...", min_values=1, max_values=1, options=options)
    async def callback(self, interaction: discord.Interaction):
        # Ẩn view và gửi lệnh phát bài hát được chọn
        await interaction.response.edit_message(content=f"✅ Đã chọn: **{self.songs_list[int(self.values[0])]['title']}**", view=None)
        await self.cog.process_song_request(self.origin_interaction, self.songs_list[int(self.values[0])], from_selection=True)

class SongSelectionView(discord.ui.View):
    def __init__(self, cog, interaction, songs_list):
        super().__init__(timeout=180); self.add_item(SongSelect(cog, interaction, songs_list))

class MusicController(discord.ui.View):
    """Bảng điều khiển nhạc đính kèm dưới tin nhắn hiển thị bài hát"""
    def __init__(self, cog, guild_id, song_info):
        super().__init__(timeout=None); self.cog = cog; self.guild_id = guild_id; self.song_info = song_info
    async def interaction_check(self, interaction: discord.Interaction):
        """Bảo mật: Chỉ người đang ở CÙNG kênh Voice với Bot mới được bấm nút"""
        guild = interaction.guild
        member = interaction.user if isinstance(interaction.user, discord.Member) else (guild.get_member(interaction.user.id) if guild else None)
        if guild and member and member.voice and guild.voice_client and member.voice.channel == guild.voice_client.channel:
            return True
        await interaction.response.send_message("❌ Bạn cần vào kênh thoại cùng Bot để dùng bảng điều khiển!", ephemeral=True)
        return False
    async def _safe_reply(self, interaction: discord.Interaction, message=None, ephemeral=False, defer=False):
        """Trả lời tin nhắn an toàn, chống crash 'Interaction Failed' của Discord"""
        if defer or message is None:
            if not interaction.response.is_done():
                await interaction.response.defer()
            return
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=ephemeral)
        else:
            await interaction.response.send_message(message, ephemeral=ephemeral)
    def create_embed(self):
        """Tạo giao diện thẻ tin nhắn (Embed) đang phát nhạc"""
        loop_status = self.cog.loops.get(self.guild_id, False)
        volume = self.cog.volumes.get(self.guild_id, 0.5)
        current_filter_name = "Off"
        current_filter_val = self.cog.current_filters.get(self.guild_id)
        for name, val in FFMPEG_FILTERS.items():
            if val == current_filter_val:
                current_filter_name = name
                break
        embed = discord.Embed(title="🎶 Đang phát nhạc", description=f"**{self.song_info['title']}**", color=discord.Color.purple())
        if self.song_info.get('thumbnail'):
            embed.set_thumbnail(url=self.song_info['thumbnail'])
        shuffle_status = "Bật" if self.cog.shuffle_modes.get(self.guild_id, False) else "Tắt"
        embed.set_footer(text=f"Vol: {int(volume*100)}% | Loop: {'Bật' if loop_status else 'Tắt'} | Shuffle: {shuffle_status} | Tune: {current_filter_name}")
        return embed
    @discord.ui.button(emoji="⏸️", style=discord.ButtonStyle.secondary, row=0, custom_id="btn_pause")
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if vc and isinstance(vc, discord.VoiceClient):
            if vc.is_playing():
                self.cog.pause_music(self.guild_id)
                button.emoji = "▶️"
                await self.cog.update_channel_status(self.guild_id, None)
            elif vc.is_paused():
                self.cog.resume_music(self.guild_id)
                button.emoji = "⏸️"
                song_title = self.song_info.get('title', 'Unknown')
                await self.cog.update_channel_status(self.guild_id, f"🎶 {song_title}"[:500])
            await self.cog.update_ui(self.guild_id)
        await self._safe_reply(interaction, defer=True)
    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.skip_song(interaction.guild_id)
        await self._safe_reply(interaction, "⏭️ Đã bỏ qua bài hát", ephemeral=True)
    @discord.ui.button(emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        enabled = self.cog.toggle_shuffle(self.guild_id)
        status = "bật" if enabled else "tắt"
        await self._safe_reply(interaction, f"🔀 Đã {status} chế độ trộn bài.", ephemeral=True)
        await self.cog.update_ui(self.guild_id)
    @discord.ui.button(emoji="🔂", style=discord.ButtonStyle.secondary, row=0)
    async def loop(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.cog.loops[self.guild_id] = not self.cog.loops.get(self.guild_id, False)
        await self.cog.update_ui(self.guild_id)
        await self._safe_reply(interaction, defer=True)
    @discord.ui.button(emoji="📜", style=discord.ButtonStyle.secondary, row=0)
    async def queue_list(self, interaction: discord.Interaction, button: discord.ui.Button):
        msg = "\n".join([
            f"{i+1}. {'▶️ ' if s is self.cog.current_songs.get(self.guild_id) else ''}{s['title']}"
            for i, s in enumerate(self.cog.queues.get(self.guild_id, [])[:10])
        ]) or "Trống"
        await self._safe_reply(interaction, f"**Hàng chờ tiếp theo:**\n{msg}", ephemeral=True)
    @discord.ui.button(emoji="🔉", style=discord.ButtonStyle.gray, row=1)
    async def vol_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_vol(interaction, -0.1) # Giảm 10%
    @discord.ui.button(emoji="🔊", style=discord.ButtonStyle.gray, row=1)
    async def vol_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_vol(interaction, 0.1) # Tăng 10%
    @discord.ui.button(emoji="🛑", style=discord.ButtonStyle.danger, row=1)
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.stop_player(interaction.guild_id)
        await self._safe_reply(interaction, "🛑 Đã tắt nhạc.", ephemeral=True)
    async def change_vol(self, interaction, change):
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if vc and vc.source:
            self.cog.volumes[self.guild_id] = round(max(0.0, min(1.0, self.cog.volumes.get(self.guild_id, 0.5) + change)), 2)
            vc.source.volume = self.cog.volumes[self.guild_id]
            await self.cog.update_ui(self.guild_id)
            await self._safe_reply(interaction, defer=True)
            return
        await self._safe_reply(interaction, "❌ Không có âm thanh để điều chỉnh.", ephemeral=True)

# Các components dành riêng cho hệ thống Playlist
class PlaylistSongSelect(discord.ui.Select):
    def __init__(self, cog, interaction, songs_list, playlist_name):
        self.cog = cog; self.origin_interaction = interaction; self.songs_list = songs_list
        options = [discord.SelectOption(label=f"{i+1}. {s['title'][:90]}", value=str(i)) for i, s in enumerate(songs_list[:25])]
        super().__init__(placeholder=f"📂 Chọn bài trong '{playlist_name}'...", min_values=1, max_values=1, options=options)
    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(content=f"✅ Chọn: **{self.songs_list[int(self.values[0])]['title']}**", view=None)
        await self.cog.process_song_request(self.origin_interaction, self.songs_list[int(self.values[0])], from_selection=True)

class PlaylistSelectionView(discord.ui.View):
    def __init__(self, cog, interaction, songs_list, playlist_name):
        super().__init__(timeout=180); self.add_item(PlaylistSongSelect(cog, interaction, songs_list, playlist_name))

class PrioritizeSelect(discord.ui.Select):
    def __init__(self, cog, interaction, queue_list):
        self.cog = cog; self.guild_id = interaction.guild_id
        options = [discord.SelectOption(label=f"{i+1}. {s['title'][:90]}", value=str(i)) for i, s in enumerate(queue_list[:25])]
        super().__init__(placeholder="🔻 Chọn bài ưu tiên...", min_values=1, max_values=1, options=options)
    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        if self.cog.prioritize_song(self.guild_id, int(self.values[0])):
            await interaction.followup.send("✅ Đã chuyển bài ngay sau bài đang phát.", ephemeral=True)
        else:
            await interaction.followup.send("❌ Không thể ưu tiên bài đang phát hoặc bài không còn trong hàng chờ.", ephemeral=True)

class PrioritizeView(discord.ui.View):
    def __init__(self, cog, interaction, queue_list):
        super().__init__(timeout=60); self.add_item(PrioritizeSelect(cog, interaction, queue_list))


# ====================================================
# 3. LÕI HỆ THỐNG ÂM NHẠC (MUSIC COG)
# ====================================================
class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # --- CÁC BIẾN QUẢN LÝ TRẠNG THÁI ---
        self.channel_status_enabled = {}
        self.queues = {} # Chứa danh sách bài hát chờ phát
        self.shuffle_modes = {}
        self.shuffle_played = {}
        self.played_songs = {}
        self.last_songs = {}
        self.requested_songs = {}
        self.force_skips = {}
        self.loops = {} # Trạng thái lặp
        self.volumes = {} # Mức âm lượng từng server
        self.current_songs = {} # Thông tin bài đang hát
        self.ui_messages = {} # Lưu lại ID tin nhắn bảng điều khiển để edit
        self.active_tasks = {} # Tác vụ vòng lặp phát nhạc (ngăn tình trạng chạy đè)
        self.manual_stops = {} # Đánh dấu người dùng cố tình bấm Stop
        self.force_skips = {} # Đánh dấu lệnh Skip
        # --- QUẢN LÝ TUA NHẠC (SEEK) ---
        self.start_times = {}
        self.current_offsets = {}
        self.seek_flags = {}
        self.seek_pos = {}
        self.pause_times = {}
        self.current_filters = {} # Lưu tên bộ lọc đang dùng (Bassboost...)
        self.idle_timers = {} # Bộ đếm thời gian AFK (15 phút)
        self.players = {}

        if not os.path.exists(DATA_FOLDER): os.makedirs(DATA_FOLDER)
        self.playlists = self.load_json(PLAYLIST_FILE)
        self.settings = self.load_json(SETTINGS_FILE)
        # Kích hoạt vòng lặp đồng bộ dữ liệu với Web Dashboard
        self.web_state_sync_task.start()
    def cog_unload(self):
        """Kích hoạt tự động khi file cog bị tải lại hoặc bot tắt"""
        self.save_queues_to_file()
        self.web_state_sync_task.cancel()
        for gid in self.bot.voice_clients:
            try: gid.disconnect(force=True)
            except: pass
    # ====================================================
    # ĐỒNG BỘ DỮ LIỆU & LẮNG NGHE LỆNH TỪ WEB DASHBOARD
    # ====================================================
    @tasks.loop(seconds=1.5)
    async def web_state_sync_task(self):
        """Dịch dữ liệu gốc sang định dạng Web hiểu, lưu vào bot.music_state"""
        # [BẢN VÁ LỖI PYLANCE] Dùng setattr và getattr để khỏi báo lỗi đỏ
        if not hasattr(self.bot, 'music_state'):
            setattr(self.bot, 'music_state', {})
        m_state = getattr(self.bot, 'music_state')
        for guild in self.bot.guilds:
            gid = guild.id
            queue = self.queues.get(gid, [])
            now_playing = self.current_songs.get(gid, None)
            web_np = None
            if now_playing:
                dur = now_playing.get('duration', 0)
                dur_str = f"{dur // 60}:{dur % 60:02d}" if isinstance(dur, int) else str(dur)
                # --- THÊM MỚI: Tính toán thời gian đang phát ---
                current_time = 0
                if gid in self.start_times:
                    if gid in self.pause_times:
                        # Nếu đang tạm dừng
                        current_time = (self.pause_times[gid] - self.start_times[gid]) + self.current_offsets.get(gid, 0)
                    else:
                        # Nếu đang phát bình thường
                        current_time = (time.time() - self.start_times[gid]) + self.current_offsets.get(gid, 0)
                # -----------------------------------------------
                web_np = {
                    'id': now_playing.get('webpage_url', ''),
                    'title': now_playing.get('title', 'Unknown'),
                    'author': now_playing.get('channel', 'Unknown'),
                    'duration': dur_str,
                    'duration_seconds': dur,       # Gửi kèm thời lượng dạng số nguyên
                    'current_time': current_time,  # Gửi thời gian hiện tại
                    'thumb': now_playing.get('thumbnail', ''),
                    'url': now_playing.get('webpage_url', '')
                }
            web_queue = []
            for s in queue:
                dur = s.get('duration', 0)
                dur_str = f"{dur // 60}:{dur % 60:02d}" if isinstance(dur, int) else str(dur)
                web_queue.append({
                    'id': s.get('webpage_url', ''),
                    'title': s.get('title', 'Unknown'),
                    'author': s.get('channel', 'Unknown'),
                    'duration': dur_str,
                    'thumb': s.get('thumbnail', ''),
                    'url': s.get('webpage_url', ''),
                    'is_current': s is now_playing,
                    'is_removable': s is not now_playing
                })
            playlists_web = []
            pl_id = 1
            for uid, pldata in self.playlists.items():
                for pl_name, songs in pldata.items():
                    playlists_web.append({'id': pl_id, 'name': pl_name, 'count': len(songs), 'icon': 'ph-playlist'})
                    pl_id += 1
            m_state[gid] = {
                'queue': web_queue,
                'now_playing': web_np,
                'volume': int(self.volumes.get(gid, self.get_default_volume(gid)) * 100),
                'is_loop': 1 if self.loops.get(gid, False) else 0,
                'is_shuffle': self.shuffle_modes.get(gid, False),
                'playlists': playlists_web
            }
    @commands.Cog.listener()
    async def on_web_music_action(self, guild_id: int, user_id: str, action: str, data: dict):
        """Bắt các sự kiện gửi từ API của Flask (Nút play, stop trên Web)"""
        guild = self.bot.get_guild(guild_id)
        if not guild: return
        vc = guild.voice_client
        try:
            if action == 'join':
                channel_id = data.get('channel_id')
                if channel_id:
                    voice_channel = guild.get_channel(int(channel_id))
                    if voice_channel:
                        if vc and vc.is_connected(): await vc.move_to(voice_channel)
                        else: await voice_channel.connect()
            elif action == 'leave':
                if vc and vc.is_connected():
                    await self.stop_player(guild_id) # Tắt nhạc và dọn dẹp hàng chờ
                    await vc.disconnect(force=True)  # Rời kênh thoại
                    await self.cleanup_on_disconnect(guild_id) # Xóa bộ đếm và trạng thái
            elif action == 'play':
                query = data.get('query')
                if not query: return
                member = guild.get_member(int(user_id))
                if member and member.voice and member.voice.channel:
                    if not vc or not vc.is_connected(): await member.voice.channel.connect()
                    elif vc.channel != member.voice.channel: await vc.move_to(member.voice.channel)
                setup_id = self.settings.get(str(guild_id), {}).get("music_channel_id")
                target_channel = self.bot.get_channel(int(setup_id)) if setup_id else None
                if is_url(query):
                    info = await self.get_song_info(query)
                    if info: await self._web_process_song(guild_id, info, target_channel)
                else:
                    res = await self.search_youtube(query)
                    if res: await self._web_process_song(guild_id, res[0], target_channel)
            elif action == 'toggle_play':
                if vc:
                    if vc.is_playing():
                        self.pause_music(guild_id)
                        await self.update_channel_status(guild_id, None)
                    elif vc.is_paused():
                        self.resume_music(guild_id)
                        song = self.current_songs.get(guild_id)
                        if song:
                            await self.update_channel_status(guild_id, f"🎶 {song.get('title', 'Unknown')}"[:500])
                    await self.update_ui(guild_id)
            elif action == 'skip':
                await self.skip_song(guild_id)
            elif action == 'play_queue':
                queue_index = data.get('queue_index')
                if queue_index is not None and self.request_queue_song(guild_id, int(queue_index)):
                    if not self.active_tasks.get(guild_id) or self.active_tasks[guild_id].done():
                        setup_id = self.settings.get(str(guild_id), {}).get("music_channel_id")
                        target_channel = self.bot.get_channel(int(setup_id)) if setup_id else None
                        if target_channel is None and vc:
                            target_channel = vc.channel
                        await self.start_playing(target_channel, guild_id)
            elif action == 'clear':
                self.clear_queue(guild_id)
                await self.update_channel_status(guild_id, None)
                await self.update_ui(guild_id)
            elif action == 'remove':
                queue_index = data.get('queue_index')
                if queue_index is not None:
                    self.remove_song(guild_id, int(queue_index))
                await self.update_ui(guild_id)
            elif action == 'volume':
                vol = int(data.get('level', 100)) / 100
                self.volumes[guild_id] = vol
                if vc and vc.source: vc.source.volume = vol
                await self.update_ui(guild_id)
            elif action == 'loop':
                self.loops[guild_id] = not self.loops.get(guild_id, False)
                await self.update_ui(guild_id)
            elif action == 'shuffle':
                self.toggle_shuffle(guild_id)
                await self.update_ui(guild_id)
            elif action == 'seek':
                position = data.get('position')
                if position is not None:
                    self.seek_song(guild_id, float(position))
                    await self.update_ui(guild_id)
            elif action == 'reorder':
                from_idx = data.get('from')
                to_idx = data.get('to')
                if from_idx is not None and to_idx is not None:
                    self.move_song(guild_id, int(from_idx), int(to_idx))
                    await self.update_ui(guild_id)
        except Exception as e:
            print(f"Lỗi khi xử lý Web Music Action: {e}")
    async def _web_process_song(self, guild_id, song_data, channel):
        """Hàm riêng để nạp nhạc từ web vào hàng đợi gốc"""
        if guild_id not in self.queues: self.queues[guild_id] = []
        if isinstance(song_data, list):
            for item in song_data:
                web_url = item.get('webpage_url') or item.get('url')
                if web_url and "http" not in web_url: web_url = f"https://www.youtube.com/watch?v={web_url}"
                final_data = {'stream_url': None, 'webpage_url': web_url, 'title': item.get('title', 'Unknown'), 'thumbnail': item.get('thumbnail'), 'channel': item.get('uploader', 'Unknown'), 'duration': item.get('duration', 0)}
                self.queues[guild_id].append(final_data)
        else:
            final_data = song_data if 'stream_url' in song_data else {
                'stream_url': None, 'webpage_url': song_data.get('webpage_url') or song_data.get('url'),
                'title': song_data['title'], 'thumbnail': song_data.get('thumbnail'), 'channel': song_data.get('channel', 'Unknown'),
                'duration': song_data.get('duration', 0)
            }
            self.queues[guild_id].append(final_data)
        # [BẢN VÁ LỖI TREO 1] Không bắt buộc phải có channel mới khởi động player
        # Nhờ vậy, Web có thể bấm Play hát bình thường dù server chưa cài /set_music
        if guild_id not in self.active_tasks or self.active_tasks[guild_id].done():
            await self.start_playing(channel, guild_id)
    # ====================================================
    # LƯU VÀ KHÔI PHỤC DỮ LIỆU JSON
    # ====================================================
    def save_queues_to_file(self):
        data = {}
        for gid, queue in self.queues.items():
            if queue or (gid in self.current_songs):
                guild = self.bot.get_guild(gid)
                if not guild or not guild.voice_client or not guild.voice_client.channel: continue
                data[str(gid)] = {
                    "queue": queue,
                    "current_song": self.current_songs.get(gid),
                    "current_index": next(
                        (index for index, song in enumerate(queue) if song is self.current_songs.get(gid)),
                        None
                    ),
                    "voice_channel_id": guild.voice_client.channel.id,
                    "loop": self.loops.get(gid, False),
                    "volume": self.volumes.get(gid, 0.5)
                }
        self.save_json(QUEUE_FILE, data)
    @commands.Cog.listener()
    async def on_ready(self):
        await self.restore_queues()
    async def restore_queues(self):
        """Khôi phục lại nhạc đang phát dở nếu bot vô tình bị crash/restart"""
        if not os.path.exists(QUEUE_FILE): return
        print("♻️ Đang khôi phục hàng đợi nhạc...")
        try:
            data = self.load_json(QUEUE_FILE)
            for gid_str, info in data.items():
                try:
                    gid = int(gid_str)
                    guild = self.bot.get_guild(gid)
                    if not guild: continue
                    self.queues[gid] = info.get("queue", [])
                    self.loops[gid] = info.get("loop", False)
                    self.volumes[gid] = info.get("volume", 0.5)
                    current_song = info.get("current_song")
                    if current_song:
                        current_index = info.get("current_index")
                        restored_song = None
                        if isinstance(current_index, int) and 0 <= current_index < len(self.queues[gid]):
                            candidate = self.queues[gid][current_index]
                            if candidate == current_song:
                                restored_song = candidate
                        if restored_song is None:
                            restored_song = next((song for song in self.queues[gid] if song == current_song), None)
                        if restored_song is None:
                            self.queues[gid].insert(0, current_song)
                            restored_song = current_song
                        self.current_songs[gid] = restored_song
                        self.seek_flags[gid] = True
                        self.seek_pos[gid] = 0
                    vc_id = info.get("voice_channel_id")
                    voice_channel = guild.get_channel(vc_id)
                    if voice_channel:
                        try:
                            if not guild.voice_client: await voice_channel.connect()
                        except: pass
                        if guild.voice_client and guild.voice_client.source:
                            guild.voice_client.source.volume = self.volumes[gid]
                        setup_id = self.settings.get(str(gid), {}).get("music_channel_id")
                        text_channel = guild.get_channel(int(setup_id)) if setup_id else None
                        if not text_channel and hasattr(voice_channel, 'send'):
                            text_channel = voice_channel
                        if text_channel and self.queues[gid]:
                            await self.start_playing(text_channel, gid)
                            print(f"✅ Đã khôi phục nhạc cho server: {guild.name}")
                except Exception as e:
                    print(f"❌ Lỗi khôi phục server {gid_str}: {e}")
            # Xóa file sau khi dùng xong để tránh khôi phục đè lần sau
            os.remove(QUEUE_FILE)
        except Exception as e:
            print(f"⚠️ Lỗi đọc file queue: {e}")
    def pause_music(self, guild_id):
        guild = self.bot.get_guild(guild_id)
        if guild and guild.voice_client and guild.voice_client.is_playing():
            guild.voice_client.pause()
            self.pause_times[guild_id] = time.time()
    def resume_music(self, guild_id):
        guild = self.bot.get_guild(guild_id)
        if guild and guild.voice_client and guild.voice_client.is_paused():
            guild.voice_client.resume()
            if guild_id in self.pause_times:
                self.start_times[guild_id] += time.time() - self.pause_times[guild_id]
                del self.pause_times[guild_id]
    def load_json(self, f): return json.load(open(f, "r", encoding="utf-8")) if os.path.exists(f) else {}
    def save_json(self, f, d):
        if not os.path.exists(DATA_FOLDER): os.makedirs(DATA_FOLDER)
        json.dump(d, open(f, "w", encoding="utf-8"), ensure_ascii=False, indent=4)
    def get_default_volume(self, gid): return self.settings.get(str(gid), {}).get("default_volume", 0.5)
    async def check_music_channel(self, interaction: discord.Interaction):
        if interaction.__class__.__name__ == 'FakeInteraction': return True
        setup_id = self.settings.get(str(interaction.guild_id), {}).get("music_channel_id")
        if setup_id and interaction.channel_id != setup_id:
            msg = f"🚫 Bạn hãy vào kênh <#{setup_id}> để yêu cầu nhạc."
            if interaction.response.is_done(): await interaction.followup.send(msg, ephemeral=True)
            else: await interaction.response.send_message(msg, ephemeral=True)
            return False
        return True
    def shuffle_queue(self, guild_id):
        return self.toggle_shuffle(guild_id)
    def toggle_shuffle(self, guild_id):
        enabled = not self.shuffle_modes.get(guild_id, False)
        self.shuffle_modes[guild_id] = enabled
        if enabled:
            self.shuffle_played[guild_id] = set()
            current = self.current_songs.get(guild_id)
            if current is not None:
                self.shuffle_played[guild_id].add(id(current))
        else:
            self.shuffle_played.pop(guild_id, None)
        return enabled
    def _select_next_song(self, guild_id):
        queue = self.queues.get(guild_id, [])
        requested = self.requested_songs.pop(guild_id, None)
        if requested is not None and any(song is requested for song in queue):
            self.played_songs.setdefault(guild_id, set()).add(id(requested))
            if self.shuffle_modes.get(guild_id, False):
                self.shuffle_played.setdefault(guild_id, set()).add(id(requested))
            return requested
        if not queue:
            return None
        if self.shuffle_modes.get(guild_id, False):
            played = self.shuffle_played.setdefault(guild_id, set())
            candidates = [song for song in queue if id(song) not in played]
            if not candidates:
                return None
            song = random.choice(candidates)
            played.add(id(song))
        else:
            current = self.current_songs.get(guild_id) or self.last_songs.get(guild_id)
            current_index = next((index for index, queued_song in enumerate(queue) if queued_song is current), -1)
            if current_index >= 0:
                song_index = current_index + 1
                if song_index >= len(queue):
                    return None
                song = queue[song_index]
            else:
                song = queue[0]
        self.played_songs.setdefault(guild_id, set()).add(id(song))
        return song
    def request_queue_song(self, guild_id, index):
        queue = self.queues.get(guild_id, [])
        if index < 0 or index >= len(queue):
            return False
        song = queue[index]
        if song is self.current_songs.get(guild_id):
            guild = self.bot.get_guild(guild_id)
            vc = guild.voice_client if guild else None
            if vc and (vc.is_playing() or vc.is_paused()):
                return False
        self.requested_songs[guild_id] = song
        self.played_songs.setdefault(guild_id, set()).discard(id(song))
        if self.shuffle_modes.get(guild_id, False):
            self.shuffle_played.setdefault(guild_id, set()).discard(id(song))
        self.force_skips[guild_id] = True
        guild = self.bot.get_guild(guild_id)
        vc = guild.voice_client if guild else None
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        return True
    def remove_song(self, guild_id, index):
        queue = self.queues.get(guild_id, [])
        if index < 0 or index >= len(queue):
            return False
        song = queue[index]
        if song is self.current_songs.get(guild_id):
            return False
        queue.pop(index)
        song_id = id(song)
        self.played_songs.get(guild_id, set()).discard(song_id)
        self.shuffle_played.get(guild_id, set()).discard(song_id)
        if self.requested_songs.get(guild_id) is song:
            self.requested_songs.pop(guild_id, None)
        return True
    def clear_queue(self, guild_id):
        self.queues.setdefault(guild_id, []).clear()
        self.played_songs.pop(guild_id, None)
        if self.shuffle_modes.get(guild_id, False):
            self.shuffle_played[guild_id] = set()
        else:
            self.shuffle_played.pop(guild_id, None)
        self.requested_songs.pop(guild_id, None)
        self.force_skips[guild_id] = True
    def prioritize_song(self, guild_id, index):
        queue = self.queues.get(guild_id, [])
        if index < 0 or index >= len(queue):
            return False
        song = queue[index]
        if song is self.current_songs.get(guild_id):
            return False
        return self.move_song(guild_id, index, self._index_after_current(guild_id, index))
    def _index_after_current(self, guild_id, moving_index):
        queue = self.queues[guild_id]
        current = self.current_songs.get(guild_id)
        current_index = next((index for index, queued_song in enumerate(queue) if queued_song is current), -1)
        if current_index < 0:
            return 0
        return current_index if moving_index < current_index else current_index + 1
    # [BẢN VÁ LỖI PYLANCE] Khai báo kiểu trả về `-> list` và sử dụng `list(cast(Any, ...))`
    async def search_youtube(self, q) -> list:
        loop = asyncio.get_event_loop()
        with yt_dlp.YoutubeDL(cast(Any, YDL_OPTIONS)) as ydl:
            try:
                info = await loop.run_in_executor(None, lambda: ydl.extract_info(f"ytsearch{SEARCH_LIMIT}:{q}", download=False))
                entries = info.get('entries', [])
                return list(cast(Any, entries))
            except:
                return []
    async def get_song_info(self, q):
        loop = asyncio.get_event_loop()
        with yt_dlp.YoutubeDL(cast(Any, YDL_OPTIONS)) as ydl:
            try:
                info = await loop.run_in_executor(None, lambda: ydl.extract_info(q, download=False))
                if 'entries' in info: return info['entries']
                return {'stream_url': info.get('url'), 'webpage_url': info.get('webpage_url', info.get('url')), 'title': info.get('title', 'Unknown'), 'thumbnail': info.get('thumbnail'), 'channel': info.get('uploader', 'Unknown'), 'duration': info.get('duration', 0)}
            except: return None
    def get_stream_info(self, url):
        try:
            opts = cast(Any, YDL_OPTIONS.copy())
            opts['extract_flat'] = False
            return yt_dlp.YoutubeDL(opts).extract_info(url, download=False)
        except: return None
    async def update_ui(self, guild_id):
        if guild_id not in self.ui_messages or guild_id not in self.current_songs: return
        msg = self.ui_messages[guild_id]; info = self.current_songs[guild_id]
        guild = self.bot.get_guild(guild_id); vc = guild.voice_client if guild else None
        if not vc: return
        view = MusicController(self, guild_id, info)
        for child in view.children:
            if getattr(child, "custom_id", None) == "btn_pause":
                setattr(child, "emoji", "▶️" if vc.is_paused() else "⏸️")
                break
        try: await msg.edit(embed=view.create_embed(), view=view)
        except: pass
    async def update_channel_status(self, guild_id, text=None, voice_channel=None):
        guild = self.bot.get_guild(guild_id)
        if not guild: return
        if voice_channel is None:
            voice_client = guild.voice_client
            voice_channel = voice_client.channel if voice_client else None
        if not voice_channel: return
        is_status_enabled = self.settings.get(str(guild_id), {}).get("status_enabled", False)
        # Clearing is independent from whether song-status updates are enabled:
        # stop/clear/disconnect must remove a stale music status either way.
        if text is not None and not is_status_enabled: return
        if isinstance(voice_channel, discord.VoiceChannel):
            try: await voice_channel.edit(status=text)
            except discord.Forbidden: print(f"⚠️ CẢNH BÁO: Bot thiếu quyền 'Set Voice Channel Status' ở kênh {voice_channel.name}")
            except Exception as e: print(f"⚠️ Lỗi cập nhật trạng thái kênh: {e}")
    # ====================================================
    # AUTO DISCONNECT (CHẾ ĐỘ AFK)
    # ====================================================
    async def idle_disconnect(self, guild_id, channel):
        try:
            print(f"⏳ Bắt đầu đếm 15 phút rời kênh {guild_id}")
            await asyncio.sleep(900)
            guild = self.bot.get_guild(guild_id)
            if guild and guild.voice_client:
                await self.stop_player(guild_id)
                await guild.voice_client.disconnect(force=True)
                if channel: await channel.send("💤 **Phòng trống quá lâu (15p), mình đi ngủ đây!**")
                if guild_id in self.ui_messages:
                    try: await self.ui_messages[guild_id].delete()
                    except: pass
                await self.cleanup_on_disconnect(guild_id)
        except asyncio.CancelledError:
            print(f"❌ Hủy đếm giờ kênh {guild_id} (Có hoạt động mới)")
        except Exception as e:
            print(f"⚠️ Lỗi khi tự động rời kênh: {e}")
        finally:
            if guild_id in self.idle_timers: del self.idle_timers[guild_id]
    async def cleanup_on_disconnect(self, guild_id, voice_channel=None):
        await self.update_channel_status(guild_id, None, voice_channel=voice_channel)
        if guild_id in self.idle_timers:
            try: self.idle_timers[guild_id].cancel()
            except: pass
            del self.idle_timers[guild_id]
        self.manual_stops[guild_id] = True
        self.force_skips[guild_id] = True
        if guild_id in self.current_songs: del self.current_songs[guild_id]
        guild = self.bot.get_guild(guild_id)
        if guild and guild.voice_client:
            try: guild.voice_client.stop()
            except: pass
        if guild_id in self.ui_messages:
            try: await self.ui_messages[guild_id].delete()
            except: pass
            del self.ui_messages[guild_id]
        if guild_id in self.active_tasks:
            task = self.active_tasks[guild_id]
            if task and not task.done():
                try: task.cancel()
                except: pass
            del self.active_tasks[guild_id]
    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.bot:
            if member.id != self.bot.user.id: return
            # --- CƠ CHẾ PROXY RECONNECT ---
            if before.channel is not None and after.channel is None:
                guild_id = before.channel.guild.id
                await self.update_channel_status(guild_id, None, voice_channel=before.channel)
                player = self.players.get(guild_id)
                if player and player.get('is_playing') and player.get('current_song'):
                    print(f"[Proxy Reconnect] Đang phục hồi kết nối cho kênh {before.channel.name}...")
                    elapsed_time = time.time() - player['start_time']
                    await asyncio.sleep(2)
                    try:
                        vc = await before.channel.connect()
                        player['vc'] = vc
                        ffmpeg_options = {
                            'before_options': f'-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -ss {elapsed_time}',
                            'options': '-vn'
                        }
                        audio_source = discord.FFmpegPCMAudio(
                            player['current_song_url'],
                            before_options=ffmpeg_options['before_options'],
                            options=ffmpeg_options['options'],
                        )
                        vc.play(
                            audio_source,
                            after=lambda e: self.bot.loop.call_soon_threadsafe(
                                asyncio.create_task,
                                self.start_playing(before.channel, guild_id),
                            ),
                        )
                        player['start_time'] = time.time() - elapsed_time
                    except Exception as e:
                        print(f"Không thể kết nối lại: {e}")
        vc = member.guild.voice_client
        if not vc or not vc.channel: return
        if (before.channel != vc.channel) and (after.channel != vc.channel): return
        guild_id = member.guild.id
        # Nếu phòng đông người trở lại -> Hủy AFK Timer
        if len(vc.channel.members) > 1:
            if guild_id in self.idle_timers:
                try:
                    self.idle_timers[guild_id].cancel()
                    del self.idle_timers[guild_id]
                except: pass
        # Nếu phòng vắng tanh -> Kích hoạt AFK Timer
        elif len(vc.channel.members) == 1:
            is_auto_leave = self.settings.get(str(guild_id), {}).get("auto_leave", True)
            if is_auto_leave:
                if guild_id not in self.idle_timers:
                    setup_id = self.settings.get(str(guild_id), {}).get("music_channel_id")
                    target_channel = self.bot.get_channel(int(setup_id)) if setup_id else vc.channel
                    if target_channel:
                        self.idle_timers[guild_id] = asyncio.create_task(self.idle_disconnect(guild_id, target_channel))
    # ====================================================
    # VÒNG LẶP PHÁT NHẠC
    # ====================================================
    async def player_loop(self, guild_id, channel):
        repeat_current = False
        while True:
            if self.manual_stops.get(guild_id, False):
                break
            is_seeking = self.seek_flags.get(guild_id, False)
            if is_seeking:
                song_data = self.current_songs[guild_id]
                self.last_songs[guild_id] = song_data
                self.played_songs.setdefault(guild_id, set()).add(id(song_data))
                if self.shuffle_modes.get(guild_id, False):
                    self.shuffle_played.setdefault(guild_id, set()).add(id(song_data))
                start_offset = self.seek_pos.get(guild_id, 0)
                self.seek_flags[guild_id] = False
            else:
                self.force_skips[guild_id] = False
                song_data = self.current_songs.get(guild_id) if repeat_current else self._select_next_song(guild_id)
                repeat_current = False
                if song_data is None:
                    await self.update_channel_status(guild_id, None)
                    if guild_id in self.current_songs: del self.current_songs[guild_id]
                    if guild_id in self.ui_messages:
                        try: await self.ui_messages[guild_id].delete()
                        except: pass
                    if guild_id in self.active_tasks: del self.active_tasks[guild_id]
                    if not self.manual_stops.get(guild_id, False):
                        target_channel = channel
                        setup_id = self.settings.get(str(guild_id), {}).get("music_channel_id")
                        if setup_id:
                            try:
                                found = self.bot.get_channel(int(setup_id))
                                if found: target_channel = found
                            except: pass
                        if target_channel:
                            await target_channel.send("✅ **Hết nhạc.**")
                        guild = self.bot.get_guild(guild_id)
                        is_auto_leave = self.settings.get(str(guild_id), {}).get("auto_leave", True)
                        if is_auto_leave and guild and guild.voice_client and guild.voice_client.channel:
                            if len(guild.voice_client.channel.members) == 1:
                                if guild_id not in self.idle_timers:
                                    # Fallback an toàn: Dùng kênh Voice làm kênh gửi thông báo nếu ko có kênh Text
                                    idle_channel = target_channel if target_channel else guild.voice_client.channel
                                    self.idle_timers[guild_id] = asyncio.create_task(self.idle_disconnect(guild_id, idle_channel))
                    if guild_id in self.manual_stops: del self.manual_stops[guild_id]
                    break
                self.current_songs[guild_id] = song_data
                self.last_songs[guild_id] = song_data
                start_offset = 0
            voice_cog = self.bot.get_cog("Voice")
            if voice_cog and guild_id in voice_cog.welcome_channels: del voice_cog.welcome_channels[guild_id]
            guild = self.bot.get_guild(guild_id)
            if not guild or not guild.voice_client or not guild.voice_client.is_connected() or not guild.voice_client.channel: break
            try:
                # [BẢN VÁ LỖI TREO 2] Dùng wait_for để chống treo vô hạn nếu YT-DLP lag
                loop = asyncio.get_event_loop()
                full_info = await asyncio.wait_for(
                    loop.run_in_executor(None, lambda: self.get_stream_info(song_data['webpage_url'])),
                    timeout=20.0
                )
                if full_info:
                    play_url = full_info.get('url')
                    song_data['title'] = full_info.get('title', song_data['title'])
                    song_data['thumbnail'] = full_info.get('thumbnail', song_data['thumbnail'])
                    song_data['duration'] = full_info.get('duration', song_data['duration'])
                    self.current_songs[guild_id] = song_data
                else:
                    play_url = song_data.get('stream_url')
                if self.requested_songs.get(guild_id) is not None and self.requested_songs[guild_id] is not song_data:
                    continue
                if self.requested_songs.get(guild_id) is song_data:
                    self.requested_songs.pop(guild_id, None)
                if not play_url:
                    if channel: await channel.send(f"⚠️ Không thể trích xuất âm thanh cho bài: **{song_data['title']}** (Có thể do YouTube chặn). Đang bỏ qua...")
                    continue
                ffmpeg_local = os.path.abspath("ffmpeg.exe")
                exe = ffmpeg_local if os.path.exists(ffmpeg_local) else "ffmpeg"
                current_opts = FFMPEG_OPTIONS.copy()
                active_filter = self.current_filters.get(guild_id)
                if active_filter:
                    current_opts['options'] = f'-af "{active_filter}" ' + current_opts.get('options', '')
                if start_offset > 0:
                    current_opts['before_options'] = f"-ss {start_offset} " + current_opts.get('before_options', '')
                source = discord.FFmpegPCMAudio(
                    play_url,
                    executable=exe,
                    before_options=current_opts.get('before_options'),
                    options=current_opts.get('options')
                )
                if self.manual_stops.get(guild_id, False):
                    break
                vol = self.volumes.get(guild_id, self.get_default_volume(guild_id))
                self.volumes[guild_id] = vol
                # --- [BẢN VÁ FALLBACK CHANNEL] Xử lý hiển thị UI nếu channel = None ---
                target_channel = channel
                saved_settings = self.settings.get(str(guild_id), {})
                music_channel_id = saved_settings.get("music_channel_id")
                if music_channel_id:
                    try:
                        found_channel = self.bot.get_channel(int(music_channel_id))
                        if found_channel: target_channel = found_channel
                    except: pass
                # Nếu vẫn không có kênh văn bản để gửi (Web yêu cầu nhạc), đành gửi Bảng điều khiển thẳng vào kênh Voice
                if not target_channel and guild.voice_client and guild.voice_client.channel:
                    target_channel = guild.voice_client.channel
                view = MusicController(self, guild_id, song_data)
                if target_channel:
                    if start_offset > 0 and guild_id in self.ui_messages:
                        try: await self.ui_messages[guild_id].edit(embed=view.create_embed(), view=view)
                        except Exception:
                            if guild_id in self.ui_messages:
                                try: await self.ui_messages[guild_id].delete()
                                except: pass
                            self.ui_messages[guild_id] = await target_channel.send(embed=view.create_embed(), view=view)
                    else:
                        if guild_id in self.ui_messages:
                            try: await self.ui_messages[guild_id].delete()
                            except: pass
                        self.ui_messages[guild_id] = await target_channel.send(embed=view.create_embed(), view=view)
                next_song = asyncio.Event()
                def after(e): self.bot.loop.call_soon_threadsafe(next_song.set)
                if guild.voice_client.is_playing(): guild.voice_client.stop()
                self.start_times[guild_id] = time.time()
                self.current_offsets[guild_id] = start_offset
                if guild_id in self.pause_times: del self.pause_times[guild_id]
                # PHÁT NHẠC VÀ ĐỢI
                guild.voice_client.play(discord.PCMVolumeTransformer(source, volume=vol), after=after)
                await self.update_channel_status(guild_id, f"🎶 {song_data['title']}"[:500])
                await next_song.wait()
                # VÒNG LẶP TIẾP TỤC SAU KHI HẾT BÀI
                if self.manual_stops.get(guild_id, False):
                    break
                if self.seek_flags.get(guild_id, False): continue
                if self.loops.get(guild_id, False) and not self.force_skips.get(guild_id, False):
                    repeat_current = True
            except asyncio.TimeoutError:
                # [BẢN VÁ LỖI TREO 2] Tự động bỏ qua bài hát nếu quá 20s YouTube không phản hồi
                print(f"⚠️ YouTube phản hồi quá chậm, đã bỏ qua bài: {song_data['title']}")
                if channel: await channel.send(f"⚠️ YouTube phản hồi quá chậm, bỏ qua bài: **{song_data['title']}**.", delete_after=10)
                continue
            except Exception as e:
                print(f"Err: {e}")
                await asyncio.sleep(1)
    async def start_playing(self, channel, guild_id):
        if guild_id in self.idle_timers:
            self.idle_timers[guild_id].cancel()
            del self.idle_timers[guild_id]
        guild = self.bot.get_guild(guild_id)
        if not guild or not guild.voice_client or not guild.voice_client.is_connected() or not guild.voice_client.channel: return
        self.manual_stops[guild_id] = False
        if guild_id not in self.active_tasks or self.active_tasks[guild_id].done():
            self.active_tasks[guild_id] = asyncio.create_task(self.player_loop(guild_id, channel))
    async def stop_player(self, guild_id):
        self.manual_stops[guild_id] = True
        self.clear_queue(guild_id)
        if guild_id in self.current_songs: del self.current_songs[guild_id]
        await self.update_channel_status(guild_id, None)
        guild = self.bot.get_guild(guild_id)
        if guild and guild.voice_client: guild.voice_client.stop()
        ui_message = self.ui_messages.pop(guild_id, None)
        if ui_message:
            try:
                await ui_message.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as error:
                print(f"⚠️ Không thể xóa bảng điều khiển nhạc của server {guild_id}: {error}")
    async def skip_song(self, guild_id):
        self.force_skips[guild_id] = True; guild = self.bot.get_guild(guild_id)
        if guild and guild.voice_client and (guild.voice_client.is_playing() or guild.voice_client.is_paused()): guild.voice_client.stop()
    def seek_song(self, guild_id, seconds):
        guild = self.bot.get_guild(guild_id)
        if not guild or not guild.voice_client or not guild.voice_client.is_connected(): return False
        self.seek_flags[guild_id] = True
        self.seek_pos[guild_id] = seconds
        if guild.voice_client.is_playing() or guild.voice_client.is_paused(): guild.voice_client.stop()
        return True
    def move_song(self, guild_id, from_idx, to_idx):
        if guild_id not in self.queues: return False
        queue = self.queues[guild_id]
        if from_idx < 0 or from_idx >= len(queue) or to_idx < 0 or to_idx >= len(queue):
            return False
        song = queue.pop(from_idx)
        queue.insert(to_idx, song)
        return True
    async def process_song_request(self, interaction, song_data, from_selection=False):
        if not await self.check_music_channel(interaction): return
        gid = interaction.guild_id
        if gid not in self.queues: self.queues[gid] = []
        vc = interaction.guild.voice_client
        if not vc:
            if interaction.user.voice: await interaction.user.voice.channel.connect(); vc = interaction.guild.voice_client
            else: return await interaction.followup.send("❌ Vào Voice đi!")
        if isinstance(song_data, list):
            count = 0
            for item in song_data:
                web_url = item.get('webpage_url') or item.get('url')
                if web_url and "http" not in web_url: web_url = f"https://www.youtube.com/watch?v={web_url}"
                final_data = {'stream_url': None, 'webpage_url': web_url, 'title': item.get('title', 'Unknown'), 'thumbnail': item.get('thumbnail'), 'channel': item.get('uploader', 'Unknown'), 'duration': item.get('duration', 0)}
                self.queues[gid].append(final_data); count += 1
            await interaction.followup.send(f"✅ Đã thêm Playlist: **{count} bài**!")
        else:
            final_data = song_data if 'stream_url' in song_data else {
                'stream_url': None, 'webpage_url': song_data.get('webpage_url') or song_data.get('url'),
                'title': song_data['title'], 'thumbnail': song_data.get('thumbnail'), 'channel': song_data.get('channel', 'Unknown'),
                'duration': song_data.get('duration', 0)
            }
            self.queues[gid].append(final_data)
            if gid not in self.active_tasks or self.active_tasks[gid].done(): await interaction.followup.send(f"▶️ Playing: **{final_data['title']}**")
            else: await interaction.followup.send(f"✅ Added: **{final_data['title']}**")
        if gid not in self.active_tasks or self.active_tasks[gid].done(): await self.start_playing(interaction.channel, gid)
    # ====================================================
    # LỆNH ĐIỀU KHIỂN (SLASH COMMANDS)
    # ====================================================
    @app_commands.command(name="set_music", description="[Admin] Set music channel")
    @app_commands.checks.has_permissions(manage_channels=True)
    async def set_music(self, interaction: discord.Interaction):
        await interaction.response.defer()
        if not interaction.channel: return await interaction.followup.send("❌ Command must be used in a channel")
        gid = str(interaction.guild_id)
        if gid not in self.settings: self.settings[gid] = {}
        self.settings[gid]["music_channel_id"] = interaction.channel.id
        self.save_json(SETTINGS_FILE, self.settings)
        chan_mention = getattr(interaction.channel, "mention", str(interaction.channel))
        await interaction.followup.send(f"✅ Channel: {chan_mention}")
    @app_commands.command(name="tune", description="Chỉnh hiệu ứng âm thanh (Bassboost, Nightcore...)")
    @app_commands.choices(effect=[
        app_commands.Choice(name="Off (Tắt)", value="Off"),
        app_commands.Choice(name="Bassboost", value="Bassboost"),
        app_commands.Choice(name="Nightcore", value="Nightcore"),
        app_commands.Choice(name="Vaporwave", value="Vaporwave"),
        app_commands.Choice(name="8D Audio", value="8D"),
        app_commands.Choice(name="Pop", value="Pop"),
        app_commands.Choice(name="Soft", value="Soft"),
        app_commands.Choice(name="Treble", value="Treble"),
    ])
    async def tune(self, interaction: discord.Interaction, effect: app_commands.Choice[str]):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer()
        gid = interaction.guild_id
        filter_str = FFMPEG_FILTERS.get(effect.value)
        self.current_filters[gid] = filter_str
        vc = interaction.guild.voice_client if interaction.guild else None
        source = getattr(vc, "source", None)
        if vc is not None and source is not None and not getattr(source, "is_stream", lambda: False)() and gid in self.start_times:
            current_pos = (time.time() - self.start_times[gid]) + self.current_offsets.get(gid, 0)
            self.seek_song(gid, current_pos)
        await interaction.followup.send(f"🎛️ Đã chỉnh hiệu ứng: **{effect.name}**")
    @app_commands.command(name="prioritize", description="Ưu tiên bài hát")
    async def prioritize(self, interaction: discord.Interaction):
        if not await self.check_music_channel(interaction): return
        gid = interaction.guild_id
        if gid not in self.queues or not self.queues[gid]: return await interaction.response.send_message("📭 Trống.", ephemeral=True)
        view = PrioritizeView(self, interaction, self.queues[gid])
        await interaction.response.send_message("📂 Chọn bài ưu tiên:", view=view, ephemeral=True)
    @app_commands.command(name="play", description="Phát nhạc")
    async def play(self, interaction: discord.Interaction, query: str):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer()
        if not isinstance(interaction.user, discord.Member): return await interaction.followup.send("❌ Lỗi Voice")
        member = interaction.user
        if not member.voice: return await interaction.followup.send("❌ Vào Voice đi bạn ơi!")
        channel = getattr(member.voice, "channel", None)
        if not interaction.guild or not getattr(interaction.guild, "voice_client", None):
            if not channel: return await interaction.followup.send("❌ Vào Voice đi bạn ơi!")
            await channel.connect()
        if is_url(query):
            info = await self.get_song_info(query)
            if not info: return await interaction.followup.send("❌ Lỗi link.")
            await self.process_song_request(interaction, info)
        else:
            res = await self.search_youtube(query)
            if not res: return await interaction.followup.send("❌ Không tìm thấy.")
            await interaction.followup.send(f"🔎 Kết quả:", view=SongSelectionView(self, interaction, res))
    @app_commands.command(name="stop", description="Dừng")
    async def stop(self, interaction: discord.Interaction):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); await self.stop_player(interaction.guild_id); await interaction.followup.send("🛑 Stopped.")
    @app_commands.command(name="skip", description="Bỏ qua")
    async def skip(self, interaction: discord.Interaction):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); await self.skip_song(interaction.guild_id); await interaction.followup.send("⏭️ Skip.")
    @app_commands.command(name="volume", description="Volume")
    async def volume(self, interaction: discord.Interaction, level: int):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); self.volumes[interaction.guild_id] = level/100
        vc = interaction.guild.voice_client if interaction.guild else None
        source = getattr(vc, "source", None) if vc is not None else None
        if source is not None: source.volume = level/100
        await self.update_ui(interaction.guild_id); await interaction.followup.send(f"🔊 Vol: {level}%")
    @app_commands.command(name="loop", description="Loop")
    async def loop(self, interaction: discord.Interaction):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); self.loops[interaction.guild_id] = not self.loops.get(interaction.guild_id, False)
        await self.update_ui(interaction.guild_id); await interaction.followup.send("🔂 Loop: " + str(self.loops[interaction.guild_id]))
    @app_commands.command(name="default_volume", description="Default Volume")
    @app_commands.checks.has_permissions(administrator=True)
    async def default_volume(self, interaction: discord.Interaction, level: int):
        await interaction.response.defer(); gid = str(interaction.guild_id)
        if gid not in self.settings: self.settings[gid] = {}
        self.settings[gid]["default_volume"] = level/100; self.save_json(SETTINGS_FILE, self.settings)
        await interaction.followup.send(f"💾 Saved.")
    @app_commands.command(name="pl_save", description="Lưu Playlist")
    async def pl_save(self, interaction: discord.Interaction, name: str):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); gid = interaction.guild_id; data = []
        if gid in self.current_songs: data.append({'title': self.current_songs[gid]['title'], 'webpage_url': self.current_songs[gid]['webpage_url'], 'duration': self.current_songs[gid].get('duration', 0)})
        if gid in self.queues:
            for s in self.queues[gid]: data.append({'title': s['title'], 'webpage_url': s['webpage_url'], 'duration': s.get('duration', 0)})
        if not data: return await interaction.followup.send("❌ Trống.")
        uid = str(interaction.user.id)
        if uid not in self.playlists: self.playlists[uid] = {}
        self.playlists[uid][name] = data; self.save_json(PLAYLIST_FILE, self.playlists)
        await interaction.followup.send(f"💾 Đã lưu **{name}**.")
    @app_commands.command(name="pl_load", description="Nạp Playlist")
    async def pl_load(self, interaction: discord.Interaction, name: str):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); uid = str(interaction.user.id)
        if uid not in self.playlists or name not in self.playlists[uid]: return await interaction.followup.send("❌ Không thấy.")
        vc = getattr(interaction.guild, 'voice_client', None) if interaction.guild is not None else None
        if not vc:
            if not isinstance(interaction.user, discord.Member): return await interaction.followup.send("❌ Bạn phải ở trong voice channel.")
            voice_state = getattr(interaction.user, 'voice', None)
            channel = getattr(voice_state, 'channel', None) if voice_state is not None else None
            if channel is None: return await interaction.followup.send("❌ Bạn phải ở trong voice channel.")
            await channel.connect()
        gid = interaction.guild_id;
        if gid not in self.queues: self.queues[gid] = []
        for s in self.playlists[uid][name]:
            self.queues[gid].append({'stream_url': None, 'webpage_url': s['webpage_url'], 'title': s['title'], 'channel': 'Playlist', 'duration': s.get('duration', 0)})
        if gid not in self.active_tasks or self.active_tasks[gid].done(): await self.start_playing(interaction.channel, gid)
        await interaction.followup.send(f"✅ Nạp playlist **{name}**.")
    @app_commands.command(name="pl_pick", description="Chọn bài Playlist")
    async def pl_pick(self, interaction: discord.Interaction, name: str):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); uid = str(interaction.user.id); gid = interaction.guild_id
        if uid not in self.playlists or name not in self.playlists[uid]: return await interaction.followup.send("❌ Không thấy.")
        all_s = self.playlists[uid][name]; busy = set()
        if gid in self.current_songs: busy.add(self.current_songs[gid].get('webpage_url'))
        if gid in self.queues:
            for s in self.queues[gid]: busy.add(s.get('webpage_url'))
        avail = [s for s in all_s if s.get('webpage_url') not in busy]
        if not avail: return await interaction.followup.send("⚠️ Tất cả bài đều đang bận!")
        view = PlaylistSelectionView(self, interaction, avail, name)
        await interaction.followup.send(f"📂 Chọn bài '{name}':", view=view)
    @app_commands.command(name="pl_list", description="Xem Playlist")
    async def pl_list(self, interaction: discord.Interaction):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); uid = str(interaction.user.id)
        if uid in self.playlists: await interaction.followup.send(f"📂 Playlist:\n" + "\n".join([f"{k}: {len(v)} bài" for k, v in self.playlists[uid].items()]))
        else: await interaction.followup.send("📭 Trống.")
    @app_commands.command(name="pl_delete", description="Xóa Playlist")
    async def pl_delete(self, interaction: discord.Interaction, name: str):
        if not await self.check_music_channel(interaction): return
        await interaction.response.defer(); uid = str(interaction.user.id)
        if uid in self.playlists and name in self.playlists[uid]: del self.playlists[uid][name]; self.save_json(PLAYLIST_FILE, self.playlists); await interaction.followup.send(f"🗑️ Đã xóa **{name}**.")
        else: await interaction.followup.send("❌ Không tìm thấy.")
    def web_add_to_playlist(self, user_id, playlist_name, song_data):
        user_id = str(user_id)
        if user_id not in self.playlists: self.playlists[user_id] = {}
        if playlist_name not in self.playlists[user_id]: self.playlists[user_id][playlist_name] = []
        for s in self.playlists[user_id][playlist_name]:
            if s['webpage_url'] == song_data['webpage_url']: return False
        self.playlists[user_id][playlist_name].append({'title': song_data['title'], 'webpage_url': song_data['webpage_url'], 'duration': song_data.get('duration', 0)})
        self.save_json(PLAYLIST_FILE, self.playlists); return True
    @app_commands.command(name="afk", description="[Admin] Bật/Tắt chế độ tự động rời kênh khi rảnh (24/7)")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(action=[
        app_commands.Choice(name="Bật/Tắt", value="toggle"),
        app_commands.Choice(name="Status", value="status"),
    ])
    async def afk(self, interaction: discord.Interaction, action: str = "toggle"):
        await interaction.response.defer()
        gid = str(interaction.guild_id)
        if gid not in self.settings: self.settings[gid] = {}
        current_status = self.settings[gid].get("auto_leave", True)
        if action == "status":
            status_text = "BẬT" if current_status else "TẮT"
            msg = f"ℹ️ Chế độ tự động rời kênh hiện đang: **{status_text}**"
            if not current_status: msg += "\n(Bot sẽ ở lại kênh Voice 24/7 kể cả khi không có ai)"
            await interaction.followup.send(msg)
            return
        new_status = not current_status
        self.settings[gid]["auto_leave"] = new_status
        self.save_json(SETTINGS_FILE, self.settings)
        status_text = "BẬT" if new_status else "TẮT"
        msg = f"✅ Chế độ tự động rời kênh: **{status_text}**"
        if not new_status: msg += "\n(Bot sẽ ở lại kênh Voice 24/7 kể cả khi không có ai)"
        if not new_status:
            if interaction.guild_id in self.idle_timers:
                self.idle_timers[interaction.guild_id].cancel()
                del self.idle_timers[interaction.guild_id]
        else:
            guild = interaction.guild
            vc = guild.voice_client if guild is not None else None
            if vc and vc.channel and isinstance(vc.channel, discord.VoiceChannel) and len(vc.channel.members) == 1:
                if interaction.guild_id not in self.idle_timers:
                    self.idle_timers[interaction.guild_id] = asyncio.create_task(self.idle_disconnect(interaction.guild_id, interaction.channel))
        await interaction.followup.send(msg)
    @app_commands.command(name="channel_status", description="Bật/Tắt tính năng trạng thái kênh")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(action=[
        app_commands.Choice(name="Xem trạng thái", value="status"),
        app_commands.Choice(name="Bật", value="enable"),
        app_commands.Choice(name="Tắt", value="disable"),
        app_commands.Choice(name="Bật/Tắt", value="toggle"),
    ])
    async def channel_status(self, interaction: discord.Interaction, action: str = "toggle"):
        await interaction.response.defer()
        guild_id = str(interaction.guild_id)
        if guild_id not in self.settings: self.settings[guild_id] = {}
        current_status = self.settings[guild_id].get("status_enabled", False)
        if action == "status":
            status_text = "đang bật" if current_status else "đang tắt"
            await interaction.followup.send(f"**Trạng thái kênh** hiện {status_text}.")
            return
        new_status = not current_status if action == "toggle" else action == "enable"
        self.settings[guild_id]["status_enabled"] = new_status
        self.save_json(SETTINGS_FILE, self.settings)
        status_text = "✅ Bật" if new_status else "❌ Tắt"
        msg = f"**Trạng thái kênh** đã được {status_text}."
        guild = interaction.guild
        if guild and guild.voice_client and guild.voice_client.channel:
            try:
                voice_channel = guild.voice_client.channel
                if isinstance(voice_channel, discord.VoiceChannel):
                    if not new_status: await voice_channel.edit(status=None)
                    elif interaction.guild_id in self.current_songs and guild.voice_client.is_playing():
                        song_title = self.current_songs[interaction.guild_id].get('title', 'Unknown')
                        await voice_channel.edit(status=f"🎶 {song_title}"[:500])
                    else:
                        await voice_channel.edit(status=None)
            except discord.Forbidden: msg += " ⚠️ Bot không có quyền chỉnh sửa trạng thái kênh."
            except Exception: pass
        await interaction.followup.send(msg)

async def setup(bot):
    await bot.add_cog(Music(bot))
