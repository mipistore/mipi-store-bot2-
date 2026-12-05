import os
import re
import discord
from discord.ext import commands
from discord import ui

# ==========================================
# KONFIGURASI TOKO
# ==========================================
STORE_NAME = "ROBUX VIA SEND"
RATE_PER_ROBUX = 145
MIN_ROBUX = 100
TICKET_CATEGORY_NAME = "🎟️ ROBUX TICKETS"
STAFF_ROLE_ID = None  # Isi ID role admin kalo ada, misal 123456789

PAYMENT_METHODS = {
    "QRIS": "Scan QRIS All Payment",
    "E-Wallet (DANA / GoPay / OVO)": "Transfer ke nomor E-Wallet admin",
    "Bank Transfer (BCA / SeaBank)": "Transfer rekening bank admin",
}

def format_idr(amount: int) -> str:
    return f"Rp{amount:,}".replace(",", ".")

def sanitize_channel_name(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", text.lower())
    return cleaned[:20] or "buyer"

def build_payment_note(method: str, total_price: int) -> str:
    price_str = format_idr(total_price)
    if method == "QRIS":
        return f"Silakan minta / scan **QRIS** pada admin di tiket ini dan kirimkan bukti bayar dengan nominal **{price_str}**."
    if method.startswith("E-Wallet"):
        return f"Silakan transfer **DANA / GoPay / OVO** senilai **{price_str}** ke nomor yang diberikan admin lalu kirim *screenshot* bukti transfer."
    return f"Silakan transfer **Bank (BCA / SeaBank)** senilai **{price_str}** ke nomor rekening yang diberikan admin lalu kirim *screenshot* bukti transfer."

# ==========================================
# MODAL FORM ORDER ROBUX
# ==========================================
class OrderRobuxModal(ui.Modal, title="✨ Order Robux — Via Send"):
    def __init__(self, selected_payment: str):
        super().__init__(timeout=300)
        self.selected_payment = selected_payment
        self.username_input = ui.TextInput(
            label="Username Roblox",
            placeholder="Contoh: MipiPlayer123 (tanpa @)",
            required=True, min_length=2, max_length=30,
        )
        self.amount_input = ui.TextInput(
            label=f"Jumlah Robux (Min. {MIN_ROBUX})",
            placeholder="Contoh: 100, 500, 2500, 10000...",
            required=True, min_length=1, max_length=12,
        )
        self.note_input = ui.TextInput(
            label="Catatan Tambahan (Opsional)",
            placeholder="Contoh: Sudah add friend / siap via send",
            required=False, max_length=120,
        )
        self.add_item(self.username_input)
        self.add_item(self.amount_input)
        self.add_item(self.note_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw_amount = self.amount_input.value.replace(".", "").replace(",", "").strip()
        if not raw_amount.isdigit():
            await interaction.response.send_message("❌ Jumlah Robux harus angka. Contoh: `100` atau `1000`.", ephemeral=True)
            return
        robux_amount = int(raw_amount)
        if robux_amount < MIN_ROBUX:
            await interaction.response.send_message(f"❌ Minimal pembelian adalah **{MIN_ROBUX} Robux** ({format_idr(MIN_ROBUX * RATE_PER_ROBUX)}).", ephemeral=True)
            return

        total_price = robux_amount * RATE_PER_ROBUX
        roblox_user = self.username_input.value.strip()
        extra_note = self.note_input.value.strip() or "-"
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("❌ Hanya bisa dipakai di server.", ephemeral=True)
            return

        category = discord.utils.get(guild.categories, name=TICKET_CATEGORY_NAME)
        if category is None:
            category = await guild.create_category(TICKET_CATEGORY_NAME)

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_messages=True, embed_links=True),
        }
        staff_mention = ""
        if STAFF_ROLE_ID:
            staff_role = guild.get_role(STAFF_ROLE_ID)
            if staff_role:
                overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True, embed_links=True, read_message_history=True)
                staff_mention = staff_role.mention

        channel_name = f"rbx-{sanitize_channel_name(roblox_user)}-{interaction.user.id % 1000}"
        ticket_channel = await guild.create_text_channel(
            name=channel_name, category=category, overwrites=overwrites,
            topic=f"Order Via Send | Buyer: {interaction.user} | Roblox: {roblox_user} | {robux_amount:,} R$ ({format_idr(total_price)})",
        )

        order_embed = discord.Embed(
            title=f"🎟️ Tiket Pesanan — {STORE_NAME}",
            description=f"Halo {interaction.user.mention}, tiket pesanan Robux kamu sudah aktif.\nMohon periksa detail pesanan di bawah ini dan tunggu admin memprosesnya.",
            color=0xC084FC,
        )
        order_embed.add_field(name="👤 Pembeli", value=interaction.user.mention, inline=True)
        order_embed.add_field(name="🎮 Username Roblox", value=f"`{roblox_user}`", inline=True)
        order_embed.add_field(name="💳 Metode Bayar", value=f"**{self.selected_payment}**", inline=True)
        order_embed.add_field(name="💎 Jumlah Robux", value=f"**{robux_amount:,} Robux**".replace(",", "."), inline=True)
        order_embed.add_field(name="🏷️ Rate", value=f"{format_idr(RATE_PER_ROBUX)} / Robux", inline=True)
        order_embed.add_field(name="💰 Total Tagihan", value=f"**{format_idr(total_price)}**", inline=True)
        order_embed.add_field(name="📝 Catatan", value=extra_note, inline=False)
        order_embed.add_field(name="📌 Langkah Pembayaran", value=build_payment_note(self.selected_payment, total_price), inline=False)
        order_embed.set_footer(text=f"{STORE_NAME} • Via Send System • Minimal {MIN_ROBUX} Robux")

        ping_text = f"{interaction.user.mention} {staff_mention}".strip()
        await ticket_channel.send(content=ping_text, embed=order_embed, view=TicketControlView())

        await interaction.response.send_message(
            f"✅ Tiket berhasil dibuat: {ticket_channel.mention}\n• Pesanan: **{robux_amount:,} Robux** ({format_idr(total_price)})\n• Metode: **{self.selected_payment}**".replace(",", "."),
            ephemeral=True,
        )

# ==========================================
# KONTROL DI DALAM CHANNEL TIKET
# ==========================================
class TicketControlView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="Claim Tiket", style=discord.ButtonStyle.secondary, emoji="🙋‍♂️", custom_id="ticket_btn_claim")
    async def claim_ticket(self, interaction: discord.Interaction, button: ui.Button):
        button.label = f"Di-claim: {interaction.user.display_name[:18]}"
        button.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(f"🛡️ Tiket ini sedang ditangani oleh {interaction.user.mention}.")

    @ui.button(label="Tandai Selesai", style=discord.ButtonStyle.success, emoji="✨", custom_id="ticket_btn_done")
    async def mark_done(self, interaction: discord.Interaction, button: ui.Button):
        done_embed = discord.Embed(
            title="✅ Transaksi Selesai",
            description=f"Pengiriman **Robux Via Send** telah diproses oleh {interaction.user.mention}.\nTerima kasih telah berbelanja di **{STORE_NAME}**! Jika tidak ada kendala lagi, silakan tutup tiket ini.",
            color=0x34D399,
        )
        await interaction.response.send_message(embed=done_embed)

    @ui.button(label="Tutup Tiket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ticket_btn_close")
    async def close_ticket(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_message("🔒 Menutup tiket dalam **3 detik**...", ephemeral=False)
        import asyncio
        await asyncio.sleep(3)
        if interaction.channel:
            await interaction.channel.delete(reason=f"Tiket ditutup oleh {interaction.user}")

# ==========================================
# PANEL UTAMA - UDAH DIBENERIN BUG NYA!
# ==========================================
class OpenTicketView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    # FIX: Pilih bayar langsung buka form, gak pake simpan sementara jadi gak ketuker!
    @ui.select(
        placeholder="💳 Pilih metode pembayaran untuk order...",
        custom_id="robux_payment_select",
        options=[
            discord.SelectOption(label="QRIS", description="Scan QRIS All Payment • Cepat & praktis", emoji="📱"),
            discord.SelectOption(label="E-Wallet (DANA / GoPay / OVO)", description="Transfer e-wallet sesuai instruksi admin", emoji="👛"),
            discord.SelectOption(label="Bank Transfer (BCA / SeaBank)", description="Transfer antar bank / sesama bank", emoji="🏦"),
        ],
    )
    async def select_payment(self, interaction: discord.Interaction, select: ui.Select):
        selected = select.values[0]
        # Langsung buka modal dengan metode yang dipilih, gak nunggu tombol lain!
        await interaction.response.send_modal(OrderRobuxModal(selected))

    @ui.button(label="Cek Kalkulator Rate", style=discord.ButtonStyle.secondary, emoji="🧮", custom_id="robux_calc_btn")
    async def calc_btn(self, interaction: discord.Interaction, button: ui.Button):
        samples = [100, 250, 500, 1000, 2500, 5000, 10000]
        lines = [f"• **{amt:,} Robux** = **{format_idr(amt * RATE_PER_ROBUX)}**".replace(",", ".") for amt in samples]
        calc_embed = discord.Embed(
            title=f"🧮 Kalkulator Harga — {STORE_NAME}",
            description=f"Rate tetap: **{format_idr(RATE_PER_ROBUX)} / Robux**\nMinimal order: **{MIN_ROBUX} Robux** • Maksimal: **Tak Terbatas**\n\n" + "\n".join(lines) + "\n\n*Bisa pesan nominal bebas berapa pun (minimal 100 Robux).*",
            color=0x38BDF8,
        )
        await interaction.response.send_message(embed=calc_embed, ephemeral=True)

def create_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title=f"✨ {STORE_NAME} • OPEN TICKET",
        description="Ingin top-up **Robux Via Send** dengan proses rapi dan cepat?\nPilih metode pembayaran di bawah untuk langsung membuka form order!",
        color=0x8B5CF6,
    )
    embed.add_field(name="💎 Rate & Ketentuan", value=f"• **Rate:** `{format_idr(RATE_PER_ROBUX)} / Robux`\n• **Minimal Order:** `{MIN_ROBUX} Robux` (`{format_idr(MIN_ROBUX * RATE_PER_ROBUX)}`)\n• **Maksimal Order:** `Tak Terbatas (Unlimited)`", inline=False)
    embed.add_field(name="🚀 Alur Order", value="1. Pilih metode pembayaran pada menu *dropdown*.\n2. Isi **Username Roblox** + **Jumlah Robux** di form.\n3. Selesaikan pembayaran di *channel* tiket dan tunggu pengiriman Via Send.", inline=False)
    embed.add_field(name="💳 Pembayaran Tersedia", value="• **QRIS**\n• **DANA / GoPay / OVO**\n• **BCA / SeaBank**", inline=True)
    embed.add_field(name="⚡ Catatan Penting", value="• Pastikan username Roblox benar\n• Kirim bukti transfer yang jelas\n• Jangan spam saat antrean ramai", inline=True)
    embed.set_footer(text=f"{STORE_NAME} • Sistem Tiket Otomatis")
    return embed

# ==========================================
# BOT & SLASH COMMAND - UDAH JADI / !!!
# ==========================================
intents = discord.Intents.default()
intents.guilds = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    bot.add_view(OpenTicketView())
    bot.add_view(TicketControlView())
    # SYNC SLASH COMMAND BIAR / MUNCUL
    try:
        synced = await bot.tree.sync()
        print(f"Udah sync {len(synced)} slash command!")
    except Exception as e:
        print(f"Gagal sync: {e}")
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")

# INI UDAH JADI SLASH COMMAND /setup_ticket !!!
@bot.tree.command(name="setup_ticket", description="Kirim panel Open Ticket Robux Via Send ke channel ini")
@discord.app_commands.checks.has_permissions(administrator=True)
async def setup_ticket_slash(interaction: discord.Interaction):
    await interaction.response.send_message(embed=create_panel_embed(), view=OpenTicketView())

@setup_ticket_slash.error
async def setup_ticket_error(interaction: discord.Interaction, error):
    if isinstance(error, discord.app_commands.errors.MissingPermissions):
        await interaction.response.send_message("❌ Perintah ini khusus **Administrator**.", ephemeral=True)

if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Environment variable DISCORD_TOKEN belum diatur di Railway!")
    bot.run(token)
