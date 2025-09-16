# -*- coding: utf-8 -*-
import discord
from discord.ext import commands
import random
import asyncio
import os
from collections import defaultdict
from typing import List, Tuple
from dotenv import load_dotenv
import sqlite3

load_dotenv()

# -------------------------
# 설정
# -------------------------

conn = sqlite3.connect("user.db")
cursor = conn.cursor()
cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid INTEGER,
    money INTEGER
)
""")

BOT_TOKEN = os.getenv("DISCORD_TOKEN")  # 여기에 토큰 넣거나 환경변수로 교체
BALANCE_FILE = "balances.json"
MIN_MAIN_BET = 1000     # 플레이어/뱅커/무승부 최소
MIN_SIDE_BET = 500      # 페어/보너스 최소
DECKS = 8               # 덱 수
BETTING_SECONDS = 15    # 배팅 시간
SUMMARY_SHOW_SECONDS = 5  # 회차 종료 후 메시지 삭제 시간

intents = discord.Intents.all()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

BALANCE_LOCK = asyncio.Lock()
games = {}  # channel_id -> AutoGame

# -------------------------
# 유틸: 잔고 저장/불러오기
# -------------------------
def register(uid: int) -> bool:
    """
    유저를 등록합니다.
    이미 등록되어 있으면 False, 새로 등록하면 True 반환
    """
    with sqlite3.connect("user.db") as conn:
        cursor = conn.cursor()
        
        # 이미 가입된 유저인지 확인
        cursor.execute("SELECT uid FROM users WHERE uid = ?", (uid,))
        if cursor.fetchone():
            return False  # 이미 가입됨
        
        # 가입 처리
        cursor.execute("INSERT INTO users (uid, money) VALUES (?, ?)", (uid, 1000))
        return True

def load_balances(uid):
    cursor.execute("SELECT money FROM users WHERE uid = ?", (uid,))
    row = cursor.fetchone()
    return row[0]

def save_balances(uid,new_money):
    cursor.execute("UPDATE users SET money = ? WHERE uid = ?", (new_money, uid))
    conn.commit()

def add_balances(uid,money):
    existing_money = load_balances(uid)
    cursor.execute("UPDATE users SET money = ? WHERE uid = ?",(money + existing_money,uid))
    conn.commit()

def get_balance_sync(user_id: int) -> int:
    balances = load_balances()
    return int(balances.get(str(user_id), 0))

def format_won(amount: int) -> str:
    return f"{amount:,}원"

# -------------------------
# 카드 관련 헬퍼
# -------------------------
SUITS = ["♠️", "♥️", "♦️", "♣️"]
RANK_NAME = {1: "A", 11: "J", 12: "Q", 13: "K"}

def make_deck(decks: int = DECKS) -> List[Tuple[int, str]]:
    deck = []
    for _ in range(decks):
        for r in range(1, 14):
            for s in SUITS:
                deck.append((r, s))
    random.shuffle(deck)
    return deck

def card_to_str(card: Tuple[int, str]) -> str:
    rank, suit = card
    name = RANK_NAME.get(rank, str(rank))
    return f"🃏 {name}{suit}"

def baccarat_card_value(rank: int) -> int:
    if rank >= 10:
        return 0
    return rank

def baccarat_score(hand: List[Tuple[int, str]]) -> int:
    s = sum(baccarat_card_value(r) for (r, _) in hand)
    return s % 10

def is_pair_initial(hand: List[Tuple[int, str]]) -> bool:
    return hand[0][0] == hand[1][0]

# -------------------------
# 써드카드 규칙 (에볼루션 룰)
# -------------------------
def apply_third_card_rule(deck: List[Tuple[int, str]],
                          player: List[Tuple[int, str]],
                          banker: List[Tuple[int, str]]) -> Tuple[List[Tuple[int, str]], List[Tuple[int, str]]]:
    p_initial_score = baccarat_score(player)
    b_initial_score = baccarat_score(banker)

    if p_initial_score <= 5:
        player.append(deck.pop())

    b_score = baccarat_score(banker)
    if len(player) == 3:
        third_value = baccarat_card_value(player[2][0])
        if b_score <= 2:
            banker.append(deck.pop())
        elif b_score == 3 and third_value != 8:
            banker.append(deck.pop())
        elif b_score == 4 and third_value in (2, 3, 4, 5, 6, 7):
            banker.append(deck.pop())
        elif b_score == 5 and third_value in (4, 5, 6, 7):
            banker.append(deck.pop())
        elif b_score == 6 and third_value in (6, 7):
            banker.append(deck.pop())
    else:
        if b_score <= 5:
            banker.append(deck.pop())

    return player, banker

# -------------------------
# 베팅 처리 클래스
# -------------------------
class AutoGame:
    def __init__(self, channel: discord.TextChannel):
        self.channel = channel
        self.round_number = 0
        self.deck = make_deck()
        self.running = False
        self.round_active = False  # 이번 회차 배팅 가능 여부
        self.bets = defaultdict(list)
        self.SIDES = [
            "플레이어", "뱅커", "무승부",
            "플레이어페어", "뱅커페어", "보너스플", "보너스뱅"
        ]

    def ensure_deck(self):
        if len(self.deck) < 52:
            self.deck = make_deck()

    def get_user_total_bet(self, user_id: int) -> int:
        total = 0
        for side, arr in self.bets.items():
            for (uid, amt) in arr:
                if uid == user_id:
                    total += int(amt)
        return total

    async def broadcast_summary_then_delete(self, title: str, description: str, seconds: int = SUMMARY_SHOW_SECONDS):
        embed = discord.Embed(title=title, description=description, color=0xF1C40F)
        msg = await self.channel.send(embed=embed)
        await asyncio.sleep(seconds)
        try:
            await msg.delete()
        except Exception:
            pass

    async def settle_bets(self, initial_player, initial_banker, final_player, final_banker):
        player_pair = is_pair_initial(initial_player)
        banker_pair = is_pair_initial(initial_banker)
        player_natural = baccarat_score(initial_player) in (8, 9)
        banker_natural = baccarat_score(initial_banker) in (8, 9)

        p_score = baccarat_score(final_player)
        b_score = baccarat_score(final_banker)
        winner = "무승부" if p_score == b_score else "플레이어" if p_score > b_score else "뱅커"

        per_user_net = defaultdict(int)
        for side, entries in self.bets.items():
            for (uid, amt) in entries:
                amt = int(amt)
                net = 0
                if side == "플레이어":
                    net = amt if winner == "플레이어" else 0 if winner == "무승부" else -amt
                elif side == "뱅커":
                    net = int(amt*0.95) if winner == "뱅커" else 0 if winner == "무승부" else -amt
                elif side == "무승부":
                    net = int(amt*8) if winner == "무승부" else -amt
                elif side == "플레이어페어":
                    net = int(amt*11) if player_pair else -amt
                elif side == "뱅커페어":
                    net = int(amt*11) if banker_pair else -amt
                elif side == "보너스플":
                    net = int(amt*30) if player_natural else -amt
                elif side == "보너스뱅":
                    net = int(amt*30) if banker_natural else -amt
                per_user_net[uid] += net

        async with BALANCE_LOCK:
            balances = load_balances()
            results = []
            for uid, net in per_user_net.items():
                old = int(balances.get(str(uid),0))
                new = max(old + int(net), 0)
                balances[str(uid)] = new
                results.append((uid, net, old, new))
            save_balances(balances)

        return winner, per_user_net, player_pair, banker_pair, player_natural, banker_natural, results

    async def start(self):
        if self.running: return
        self.running = True
        try:
            while self.running:
                self.round_number += 1
                self.bets.clear()
                self.ensure_deck()
                self.round_active = True

                embed = discord.Embed(
                    title=f"🎮 회차 {self.round_number} 배팅 시작!",
                    description=f"아래 버튼으로 배팅하세요. (메인 최소 {format_won(MIN_MAIN_BET)}, 페어/보너스 최소 {format_won(MIN_SIDE_BET)})\n배팅 시간: {BETTING_SECONDS}초",
                    color=0x2E86C1
                )
                embed.set_footer(text="플레이어/뱅커는 동시에 배팅할 수 없습니다. 무승부/페어/보너스는 메인과 함께 가능합니다.")
                view = BettingView(self)
                betting_msg = await self.channel.send(embed=embed, view=view)

                for sec in range(BETTING_SECONDS, 0, -1):
                    embed.description = f"배팅 시간 남음: {sec}초"
                    try: await betting_msg.edit(embed=embed, view=view)
                    except: pass
                    await asyncio.sleep(1)

                self.round_active = False  # 배팅 종료
                await self.channel.send(f"⏰ 회차 {self.round_number} 배팅 마감!")

                summary = ""
                any_bet = False
                for side in self.SIDES:
                    arr = self.bets.get(side, [])
                    if arr:
                        any_bet = True
                        total = sum(int(a[1]) for a in arr)
                        summary += f"**{side}**: {len(arr)}명, 총 {format_won(total)}\n"
                if not any_bet:
                    summary = "❌ 이번 회차에는 아무도 배팅하지 않았습니다."
                summary_msg = await self.channel.send(embed=discord.Embed(title="📊 배팅 결과 요약", description=summary, color=0xF1C40F))
                await asyncio.sleep(SUMMARY_SHOW_SECONDS)
                await summary_msg.delete()

                # 카드 뽑기
                initial_player = [self.deck.pop(), self.deck.pop()]
                initial_banker = [self.deck.pop(), self.deck.pop()]
                player, banker = initial_player.copy(), initial_banker.copy()
                player, banker = apply_third_card_rule(self.deck, player, banker)

                p_score = baccarat_score(player)
                b_score = baccarat_score(banker)
                winner_text = "무승부 🟢" if p_score == b_score else "플레이어 🟦" if p_score > b_score else "뱅커 🔴"

                final_embed = discord.Embed(title=f"🎉 회차 {self.round_number} 결과", color=0x00FFAA)
                final_embed.add_field(name="플레이어", value=f"{' '.join(card_to_str(c) for c in player)} ({p_score})", inline=False)
                final_embed.add_field(name="뱅커", value=f"{' '.join(card_to_str(c) for c in banker)} ({b_score})", inline=False)
                final_embed.add_field(name="결과", value=winner_text, inline=False)
                result_msg = await self.channel.send(embed=final_embed)

                settle = await self.settle_bets(initial_player, initial_banker, player, banker)
                _, _, _, _, _, _, results = settle

                if results:
                    result_lines = [f"<@{uid}> : `{('+' if net>=0 else '')}{net:,}원` → 잔고: `{new:,}원`" for uid, net, old, new in results]
                    settle_msg = await self.channel.send(embed=discord.Embed(title="💸 정산 내역", description="\n".join(result_lines), color=0xF39C12))
                    await asyncio.sleep(SUMMARY_SHOW_SECONDS)
                    await settle_msg.delete()
                else:
                    no_settle_msg = await self.channel.send("이번 회차에 배팅한 유저가 없어 정산이 없습니다.")
                    await asyncio.sleep(SUMMARY_SHOW_SECONDS)
                    await no_settle_msg.delete()

                await asyncio.sleep(3)
                try:
                    await betting_msg.delete()
                except:
                    pass

                await asyncio.sleep(1)
        finally:
            self.running = False

    def stop(self):
        self.running = False

# -------------------------
# 베팅 모달 및 뷰
# -------------------------
class BettingModal(discord.ui.Modal):
    def __init__(self, game: AutoGame, side_key: str, min_bet: int):
        super().__init__(title=f"{side_key} 배팅")
        self.game, self.side_key, self.min_bet = game, side_key, min_bet
        self.amount = discord.ui.TextInput(
            label=f"배팅 금액 (최소 {format_won(self.min_bet)})",
            placeholder="숫자만 입력 (예: 5000)", required=True, style=discord.TextStyle.short, max_length=12
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        if not self.game.round_active:
            await interaction.response.send_message("❌ 현재 회차는 배팅이 종료되었습니다.", ephemeral=True)
            return

        try: amt = int(self.amount.value.replace(",", "").strip())
        except: 
            await interaction.response.send_message("❌ 금액은 숫자만 입력하세요.", ephemeral=True)
            return
        if amt < self.min_bet:
            await interaction.response.send_message(f"❌ 최소 배팅 금액은 {format_won(self.min_bet)} 입니다.", ephemeral=True)
            return

        uid = interaction.user.id
        if self.side_key == "플레이어" and any(b[0]==uid for b in self.game.bets.get("뱅커", [])):
            await interaction.response.send_message("❌ 이미 뱅커에 배팅하셨습니다.", ephemeral=True); return
        if self.side_key == "뱅커" and any(b[0]==uid for b in self.game.bets.get("플레이어", [])):
            await interaction.response.send_message("❌ 이미 플레이어에 배팅하셨습니다.", ephemeral=True); return

        user_balance = get_balance_sync(uid)
        already_bet = self.game.get_user_total_bet(uid)
        if user_balance < already_bet + amt:
            await interaction.response.send_message(f"❌ 잔고 부족 ({format_won(user_balance)} / 이미 배팅: {format_won(already_bet)})", ephemeral=True)
            return

        self.game.bets[self.side_key].append((uid, amt))
        await interaction.response.send_message(f"✅ {interaction.user.mention}님, **{self.side_key}**에 {format_won(amt)} 배팅 완료!", ephemeral=True)

class BettingView(discord.ui.View):
    def __init__(self, game: AutoGame):
        super().__init__(timeout=None)
        self.game = game

    @discord.ui.button(label="플레이어 🟦", style=discord.ButtonStyle.blurple, row=0)
    async def player_bet(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BettingModal(self.game, "플레이어", MIN_MAIN_BET))

    @discord.ui.button(label="뱅커 🔴", style=discord.ButtonStyle.danger, row=0)
    async def banker_bet(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BettingModal(self.game, "뱅커", MIN_MAIN_BET))

    @discord.ui.button(label="무승부 🟢 (8:1)", style=discord.ButtonStyle.success, row=0)
    async def tie_bet(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BettingModal(self.game, "무승부", MIN_MAIN_BET))

    @discord.ui.button(label="플레이어 페어 🟦 (11:1)", style=discord.ButtonStyle.secondary, row=1)
    async def player_pair(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BettingModal(self.game, "플레이어페어", MIN_SIDE_BET))

    @discord.ui.button(label="뱅커 페어 🔴 (11:1)", style=discord.ButtonStyle.secondary, row=1)
    async def banker_pair(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BettingModal(self.game, "뱅커페어", MIN_SIDE_BET))

    @discord.ui.button(label="보너스(플레이어) ⭐ (30:1)", style=discord.ButtonStyle.secondary, row=1)
    async def bonus_player(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BettingModal(self.game, "보너스플", MIN_SIDE_BET))

    @discord.ui.button(label="보너스(뱅커) ⭐ (30:1)", style=discord.ButtonStyle.secondary, row=1)
    async def bonus_banker(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BettingModal(self.game, "보너스뱅", MIN_SIDE_BET))

# -------------------------
# 슬래시 명령어: 게임 시작/중지
# -------------------------
GUILD_ID = 1417156912465842302  # 테스트할 서버 ID

@bot.tree.command(name="게임시작", description="자동게임 시작 (관리자만)")
async def slash_start(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ 관리자만 시작 가능", ephemeral=True)
        return
    if interaction.channel.id in games and games[interaction.channel.id].running:
        await interaction.response.send_message("❌ 이미 실행중", ephemeral=True)
        return
    game = AutoGame(interaction.channel)
    games[interaction.channel.id] = game
    bot.loop.create_task(game.start())
    await interaction.response.send_message("✅ 자동게임 시작!", ephemeral=True)

@bot.tree.command(name="게임중지", description="자동게임 중지 (관리자만)")
async def slash_stop(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ 관리자만 중지 가능", ephemeral=True)
        return
    if interaction.channel.id not in games:
        await interaction.response.send_message("❌ 실행중인 게임 없음", ephemeral=True)
        return
    games[interaction.channel.id].stop()
    await interaction.response.send_message("🛑 자동게임 중지 요청됨.", ephemeral=True)

@bot.tree.command(name="수동충전", description="잔액 충전 (관리자 전용)", )
async def slash_charge(interaction: discord.Interaction, user: discord.Member, amount: int, ):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ 관리자만 사용 가능", ephemeral=True)
        return
    else:
        add_balances(user.id,amount)
        balance = load_balances(user.id)
        await interaction.response.send_message(f'<@{user.id}> 님에게 {amount}₩ 만큼 충전했습니다, 현재 잔액 {balance}₩', ephemeral=True)

@bot.tree.command(name="잔액", description="잔액을 확인합니다.")
async def slash_balance(interaction: discord.Interaction):
    balance = load_balances(interaction.user.id)
    await interaction.response.send_message(f'{interaction.user.mention}님의 현재 잔액은 {balance}₩ 입니다.', ephemeral=True)

@bot.tree.command(name="가입", description="게임에 등록합니다.")
async def slash_register(interaction: discord.Interaction):
    success = register(interaction.user.id)
    
    if success:
        await interaction.response.send_message(
            f"{interaction.user.mention}님 가입이 완료되었습니다 ✅", ephemeral=True
        )
    else:
        await interaction.response.send_message(
            f"{interaction.user.mention}님은 이미 가입되어 있습니다 ❌", ephemeral=True
        )

# -------------------------
# 봇 준비 완료
# -------------------------
@bot.event
async def on_ready():
    print(f"✅ 로그인됨: {bot.user}")
    try:
        await bot.tree.sync()
    except Exception as e:
        print("❌ 슬래시 동기화 오류:", e)


bot.run(BOT_TOKEN) 
