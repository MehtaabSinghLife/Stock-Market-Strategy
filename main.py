import math
from AlgorithmImports import *


class CustomGlobalFundamentalIndex(QCAlgorithm):

    def initialize(self):
        # =====================================================================
        # THE CONTROL PANEL (Version 10.4 - Live Dashboard & Production Ready)
        # =====================================================================
        self.set_start_date(2026, 1, 1)
        self.set_end_date(2026, 9, 1)
        self.set_cash(100000)
        self.target_index_size = 20

        # Pool Breadth: Top (20 * 25) by MarketCap = Top 500 US large-caps
        self.universe_breadth_mult = 20
        self.min_liquidity_percentile = 0.15          # Drops least liquid 15% tail
        self.institutional_capacity_throttle = True   # Liquidity-adjusted cap (conviction mode)

        # ---> MULTI-FACTOR SENSITIVITY CONTROLS <---
        self.use_log_size = True    # ln(geom_cash_size)
        self.use_log_val  = True    # ln(1 + fcf_yield * 100)
        self.exp_size     = 1.00    # Cash flow size exponent
        self.exp_roic     = 1.00    # ROIC quality exponent
        self.exp_growth   = 1.00    # Revenue growth exponent
        self.exp_val      = 1.00    # Valuation yield exponent
        self.exp_vol      = 2.00    # Inverse Variance (Markowitz / Kelly penalty)
        self.vol_lookback = 126     # 126 trading days (~6 calendar months)

        # AUTO-SCALING HYSTERESIS BUFFERS (Functions of target_index_size):
        self.entry_rank_buffer = int(self.target_index_size * 0.70)  
        self.exit_rank_buffer  = int(self.target_index_size * 1.35)  
        self.drift_tolerance   = max(0.001, 0.375 / self.target_index_size)

        # ---> PORTFOLIO WEIGHTING ENGINE <---
        # "EQUAL_WEIGHT": Peak Champion architecture (3.98% each with quarterly harvest)
        # "CONVICTION": Metric-weighted with single-stock cap
        self.weight_distribution_mode = "EQUAL_WEIGHT"
        self.max_single_stock_weight  = 0.100         # 10.0% Single-Stock Cap 

        self.weight_metric = "PURE_COMPOUNDER"
        self.use_inverse_volatility = True
        self.include_global_adrs = True
        self.rebalance_months = 3                 
        # =====================================================================

        # Benchmark: SPY Total Return (Dividends Reinvested + Splits via ADJUSTED)
        self.spy = self.add_equity(
            "SPY",
            Resolution.DAILY,
            data_normalization_mode=DataNormalizationMode.ADJUSTED
        ).symbol
        self.set_benchmark(self.spy)

        self.settings.minimum_order_margin_portfolio_percentage = 0
        self.settings.free_portfolio_value_percentage = 0.001  # 0.1% cash execution buffer

        self.universe_settings.resolution = Resolution.DAILY
        self.current_holdings = set()
        self.target_weights = {}
        self.rebalance_stage = 0
        self.stage2_days_elapsed = 0
        self.pending_liquidations = set()
        self.pending_buys = {}

        # Benchmark & Pure Line Chart Setup
        self.first_bar_date = None
        self.spy_start_price = None
        self.last_plot_date = None
        self.trading_days_seen = 0

        # Adjust chart resolution: daily in live mode, sampled in multi-decade backtests
        if self.live_mode:
            self.plot_every_n_days = 1
        else:
            total_days = max(1, (self.end_date - self.start_date).days)
            self.plot_every_n_days = max(1, int(math.ceil((total_days * 0.70) / 3800.0)))

        # 1. Dedicated Pure Line Chart Tab ("Equity Curve (Line)")
        line_chart = Chart("Equity Curve (Line)")
        line_chart.add_series(Series("Index Equity ($100k)", SeriesType.LINE, "$", Color.from_argb(255, 107, 0)))
        line_chart.add_series(Series("S&P 500 Total Return ($100k)", SeriesType.LINE, "$", Color.from_argb(56, 189, 248)))
        self.add_chart(line_chart)

        # 2. Strategy Equity Tab
        se_chart = Chart("Strategy Equity")
        se_chart.add_series(Series("Index Line ($100k)", SeriesType.LINE, "$", Color.from_argb(255, 107, 0)))
        se_chart.add_series(Series("S&P 500 Total Return ($100k)", SeriesType.LINE, "$", Color.from_argb(56, 189, 248)))
        self.add_chart(se_chart)

        # Reboot-safe rebalance state with permission-safe fallback
        self.last_rebalance_year = -1
        self.last_rebalance_month = -1
        if self.live_mode:
            try:
                if self.object_store.contains_key("last_rebalance_ym"):
                    ym = self.object_store.read("last_rebalance_ym").split("-")
                    self.last_rebalance_year = int(ym[0])
                    self.last_rebalance_month = int(ym[1])
                    self.log(f"[STATE] Restored rebalance schedule: {self.last_rebalance_year}-{self.last_rebalance_month}")
            except Exception as e:
                self.log(f"[STATE] ObjectStore access bypassed ({e}). Active portfolio memory fallback enabled.")

        self.add_universe(self.select_fundamental_universe)

    def get_stat(self, obj, attr_name, period="one_year", default=0.0):
        attr = getattr(obj, attr_name, None)
        if attr is None:
            return default
        if hasattr(attr, period):
            val = getattr(attr, period)
        else:
            val = getattr(attr, "value", attr)
        try:
            res = float(val)
            if math.isnan(res) or math.isinf(res) or res <= -900:
                return default
            return res
        except:
            return default

    def select_fundamental_universe(self, fundamental: list[Fundamental]) -> list[Symbol]:
        # Live Reboot Guard: If container restarted while invested, lock schedule to avoid double rebalance
        if self.live_mode and self.last_rebalance_month == -1 and self.portfolio.invested:
            self.last_rebalance_month = self.time.month
            self.last_rebalance_year = self.time.year
            self.log(f"[REBOOT GUARD] Container restarted while invested. Next rebalance locked for {self.rebalance_months} months.")
            return Universe.UNCHANGED

        # Quarterly/Semi-Annual Schedule Check
        if self.last_rebalance_month != -1:
            months_passed = (self.time.year - self.last_rebalance_year) * 12 + (self.time.month - self.last_rebalance_month)
            if months_passed < self.rebalance_months:
                return Universe.UNCHANGED

        # STEP 1: Corporate Structure Filter & Share-Class Deduplication
        deduped_companies = {}

        for f in fundamental:
            if not f.has_fundamental_data or f.price <= 5 or f.market_cap <= 0 or f.dollar_volume <= 0:
                continue

            # Exclude K-1 Limited Partnerships / MLPs
            if f.company_reference.is_limited_partnership:
                continue

            if not self.include_global_adrs:
                if f.security_reference.is_depositary_receipt or f.company_reference.country_id != "USA":
                    continue

            comp_id = f.company_reference.company_id
            if not comp_id:
                continue

            # Deduplicate multiple share classes: preserve the most liquid
            if comp_id not in deduped_companies or f.dollar_volume > deduped_companies[comp_id].dollar_volume:
                deduped_companies[comp_id] = f

        if not deduped_companies:
            return Universe.UNCHANGED

        # STEP 2: Scale-Invariant Pool Construction
        pool_size = self.target_index_size * self.universe_breadth_mult
        by_mcap = sorted(deduped_companies.values(), key=lambda x: x.market_cap, reverse=True)
        mcap_pool = by_mcap[:min(len(by_mcap), pool_size)]

        by_dvol = sorted(mcap_pool, key=lambda x: x.dollar_volume, reverse=True)
        keep_dvol_count = max(1, int(len(by_dvol) * (1.0 - self.min_liquidity_percentile)))
        dvol_cutoff = by_dvol[keep_dvol_count - 1].dollar_volume

        valid_companies = {}

        # STEP 3: Multi-Factor Fundamental Scoring
        for f in mcap_pool:
            if f.dollar_volume < dvol_cutoff:
                continue

            metric_value = 0

            if self.weight_metric == "PURE_COMPOUNDER":
                sales_yield  = self.get_stat(f.valuation_ratios, "sales_yield")
                fcf_yield    = self.get_stat(f.valuation_ratios, "fcf_yield")
                gross_margin = self.get_stat(f.operation_ratios, "gross_margin")
                roic_1y      = self.get_stat(f.operation_ratios, "roic", "one_year")
                roic_3y      = self.get_stat(f.operation_ratios, "roic", "three_years")
                rev_growth_1 = self.get_stat(f.operation_ratios, "revenue_growth", "one_year")
                rev_growth_3 = self.get_stat(f.operation_ratios, "revenue_growth", "three_years")

                roic   = 0.5 * roic_1y + 0.5 * (roic_3y if roic_3y > 0 else roic_1y)
                growth = 0.5 * rev_growth_1 + 0.5 * (rev_growth_3 if rev_growth_3 > -0.5 else rev_growth_1)

                min_growth_req = 0.04  # Secular growth filter hurdle (+4% blended revenue growth)

                if 0 < sales_yield < 10.0 and 0 < fcf_yield < 1.0 and 0 < gross_margin <= 1.0 and roic > 0 and growth > min_growth_req:
                    revenue_dollars      = f.market_cap * sales_yield
                    gross_profit_dollars = revenue_dollars * gross_margin
                    fcf_dollars          = f.market_cap * fcf_yield

                    geom_cash_size = math.sqrt(gross_profit_dollars * fcf_dollars)

                    # 1. Cash Flow Size under Natural Logarithm:
                    if self.use_log_size:
                        size_term = math.log(max(2.0, geom_cash_size)) ** self.exp_size
                    else:
                        size_term = geom_cash_size ** self.exp_size

                    # 2. Valuation (FCF Yield) under Natural Logarithm:
                    clamped_fcf_yield = max(0.01, min(fcf_yield, 0.25))
                    if self.use_log_val:
                        val_term = math.log(1.0 + clamped_fcf_yield * 100.0) ** self.exp_val
                    else:
                        val_term = clamped_fcf_yield ** self.exp_val

                    # 3. ROIC & Growth terms:
                    roic_term   = min(roic, 1.0) ** self.exp_roic
                    growth_term = max(0.10, 1.0 + min(growth, 1.0)) ** self.exp_growth

                    metric_value = size_term * roic_term * growth_term * val_term

            elif self.weight_metric == "FCF":
                fcf_yield = self.get_stat(f.valuation_ratios, "fcf_yield")
                if 0 < fcf_yield < 1.0:
                    metric_value = f.market_cap * fcf_yield

            elif self.weight_metric == "MCAP":
                metric_value = f.market_cap

            if metric_value <= 0:
                continue

            comp_id = f.company_reference.company_id
            valid_companies[comp_id] = {
                "symbol": f.symbol,
                "metric": metric_value,
                "volume": f.dollar_volume
            }

        if not valid_companies:
            return Universe.UNCHANGED

        self.last_rebalance_month = self.time.month
        self.last_rebalance_year = self.time.year

        # Safe-wrapped ObjectStore save for live mode
        if self.live_mode:
            try:
                self.object_store.save("last_rebalance_ym", f"{self.time.year}-{self.time.month}")
            except Exception:
                pass

        if self.portfolio.invested:
            self.current_holdings = {
                kvp.key for kvp in self.portfolio
                if kvp.value.invested and kvp.key != self.spy
            }

        ranked_list = sorted(valid_companies.values(), key=lambda x: x["metric"], reverse=True)

        # STEP 4: Turnover Hysteresis Buffers (70% Entry / 135% Exit)
        selected_items = []
        selected_symbols = set()

        for item in ranked_list[:self.entry_rank_buffer]:
            selected_items.append(item)
            selected_symbols.add(item["symbol"])

        for item in ranked_list[self.entry_rank_buffer:self.exit_rank_buffer]:
            if len(selected_items) >= self.target_index_size:
                break
            if item["symbol"] in self.current_holdings:
                selected_items.append(item)
                selected_symbols.add(item["symbol"])

        for item in ranked_list:
            if len(selected_items) >= self.target_index_size:
                break
            if item["symbol"] not in selected_symbols:
                selected_items.append(item)
                selected_symbols.add(item["symbol"])

        # STEP 5: Inverse Volatility Denominator Adjustment
        if self.use_inverse_volatility and selected_items:
            syms = [x["symbol"] for x in selected_items]
            try:
                hist = self.history(syms, self.vol_lookback, Resolution.DAILY)
                if not hist.empty and "close" in hist.columns:
                    hist = hist.loc[~hist.index.duplicated(keep="last")]
                    closes = hist["close"].unstack(level=0)
                    vols = closes.pct_change().std()
                    counts = closes.count()

                    vol_map = {}
                    count_map = {}
                    valid_vols = []
                    min_bars_required = int(self.vol_lookback * 0.50)

                    for col in vols.index:
                        v = vols[col]
                        c = counts[col]
                        vol_map[col] = v
                        vol_map[str(col)] = v
                        count_map[col] = c
                        count_map[str(col)] = c
                        if c >= min_bars_required and not math.isnan(v) and v > 0:
                            valid_vols.append(float(v))

                    # Cross-sectional median volatility fallback
                    valid_vols.sort()
                    median_vol = valid_vols[len(valid_vols) // 2] if valid_vols else 0.02

                    for item in selected_items:
                        sym = item["symbol"]
                        bars_count = count_map.get(sym, count_map.get(str(sym), count_map.get(str(sym.id), 0)))
                        raw_vol = vol_map.get(sym, vol_map.get(str(sym), vol_map.get(str(sym.id), median_vol)))
                        if bars_count < min_bars_required or math.isnan(raw_vol) or raw_vol <= 0:
                            raw_vol = median_vol
                        clamped_vol = max(0.008, min(float(raw_vol), 0.060))
                        item["metric"] = item["metric"] / (clamped_vol ** self.exp_vol)
            except Exception as e:
                self.debug(f"[{self.time.date()}] Volatility scaling fallback triggered: {e}")

        # STEP 6: Target Weight Allocation
        self.target_weights.clear()
        total_portfolio_target = 0.995  # 99.5% capital deployed (0.5% cash buffer)

        if selected_items:
            n_items = len(selected_items)

            # -----------------------------------------------------------------
            # ARCHITECTURE A: EQUAL-WEIGHT REBALANCING HARVEST (Peak Champion)
            # -----------------------------------------------------------------
            if self.weight_distribution_mode == "EQUAL_WEIGHT":
                equal_weight = total_portfolio_target / max(1, n_items)
                for item in selected_items:
                    self.target_weights[item["symbol"]] = equal_weight

            # -----------------------------------------------------------------
            # ARCHITECTURE B: CONVICTION WEIGHTING WITH LIQUIDITY THROTTLING
            # -----------------------------------------------------------------
            else:
                raw_scores = {item["symbol"]: item["metric"] for item in selected_items}
                sorted_vols = sorted(item["volume"] for item in selected_items)
                median_dvol = max(1.0, sorted_vols[len(sorted_vols) // 2])
                equal_weight_floor = total_portfolio_target / max(1, n_items)

                sym_max_cap = {}
                for item in selected_items:
                    sym = item["symbol"]
                    if self.institutional_capacity_throttle:
                        rel_liq = min(1.0, math.sqrt(item["volume"] / median_dvol))
                        sym_max_cap[sym] = max(equal_weight_floor, self.max_single_stock_weight * rel_liq)
                    else:
                        sym_max_cap[sym] = self.max_single_stock_weight

                capped_symbols = set()
                for _ in range(10):
                    uncapped_score_sum = sum(score for sym, score in raw_scores.items() if sym not in capped_symbols)
                    capped_weight_sum = sum(self.target_weights[sym] for sym in capped_symbols)
                    remaining_weight = total_portfolio_target - capped_weight_sum
                    if uncapped_score_sum <= 0 or remaining_weight <= 0:
                        break
                    newly_capped = False
                    for sym, score in raw_scores.items():
                        if sym not in capped_symbols:
                            w = (score / uncapped_score_sum) * remaining_weight
                            cap_for_sym = sym_max_cap[sym]
                            if w > cap_for_sym:
                                self.target_weights[sym] = cap_for_sym
                                capped_symbols.add(sym)
                                newly_capped = True
                            else:
                                self.target_weights[sym] = w
                    if not newly_capped:
                        break

        self.current_holdings = selected_symbols
        self.rebalance_stage = 1
        self.stage2_days_elapsed = 0

        return list(self.target_weights.keys())

    def on_data(self, data: Slice):
        if self.first_bar_date is None:
            self.first_bar_date = self.time.date()
        if self.spy_start_price is None and self.securities[self.spy].price > 0:
            self.spy_start_price = self.securities[self.spy].price

        # Update Live Console Dashboard KPI Badges
        if self.live_mode and self.portfolio.total_portfolio_value > 0:
            self.set_runtime_statistic("Portfolio Equity", f"${self.portfolio.total_portfolio_value:,.2f}")
            self.set_runtime_statistic("Active Compounders", f"{len(self.current_holdings)} / {self.target_index_size}")
            self.set_runtime_statistic("Cash Reserve", f"${self.portfolio.cash:,.2f}")
            if self.spy_start_price and self.securities[self.spy].price > 0:
                spy_perf = ((self.securities[self.spy].price / self.spy_start_price) - 1.0) * 100
                idx_perf = ((self.portfolio.total_portfolio_value / 100000.0) - 1.0) * 100
                self.set_runtime_statistic("Alpha vs SPY", f"{idx_perf - spy_perf:+.2f}%")

        # Plot pure Line Chart comparison (Index vs. S&P 500 Total Return)
        current_date = self.time.date()
        if current_date != self.last_plot_date and self.spy_start_price and self.securities[self.spy].price > 0:
            self.trading_days_seen += 1
            self.last_plot_date = current_date

            if (self.trading_days_seen % self.plot_every_n_days == 0) or (self.trading_days_seen == 1):
                idx_val = self.portfolio.total_portfolio_value
                spy_tr_val = 100000.0 * (self.securities[self.spy].price / self.spy_start_price)

                self.plot("Equity Curve (Line)", "Index Equity ($100k)", idx_val)
                self.plot("Equity Curve (Line)", "S&P 500 Total Return ($100k)", spy_tr_val)

                self.plot("Strategy Equity", "Index Line ($100k)", idx_val)
                self.plot("Strategy Equity", "S&P 500 Total Return ($100k)", spy_tr_val)

        if self.rebalance_stage == 0 or self.portfolio.total_portfolio_value <= 0:
            return

        # Stage 1: Liquidate non-target assets and down-trim overweight positions
        if self.rebalance_stage == 1:
            self.pending_buys.clear()
            self.pending_liquidations.clear()

            for kvp in self.portfolio:
                symbol = kvp.key
                holding = kvp.value
                if holding.invested and symbol not in self.target_weights and symbol != self.spy:
                    if self.securities[symbol].price > 0 and self.securities[symbol].is_tradable:
                        self.liquidate(symbol, tag="Killed from Index")
                    else:
                        self.pending_liquidations.add(symbol)

            for symbol, target_w in self.target_weights.items():
                is_invested = self.portfolio[symbol].invested
                current_w = self.portfolio[symbol].holdings_value / self.portfolio.total_portfolio_value
                diff = target_w - current_w

                if is_invested and diff < -self.drift_tolerance:
                    if self.securities[symbol].price > 0 and self.securities[symbol].is_tradable:
                        self.set_holdings(symbol, target_w)
                    else:
                        self.pending_buys[symbol] = target_w
                elif (not is_invested) or (diff > self.drift_tolerance):
                    self.pending_buys[symbol] = target_w

            self.rebalance_stage = 2
            return

        # Stage 2: Staged buy orders with execution retry
        if self.rebalance_stage == 2:
            self.stage2_days_elapsed += 1

            if self.pending_liquidations:
                liq_done = []
                for symbol in self.pending_liquidations:
                    if not self.portfolio[symbol].invested:
                        liq_done.append(symbol)
                    elif self.securities[symbol].price > 0 and self.securities[symbol].is_tradable:
                        self.liquidate(symbol, tag="Killed from Index (Retry)")
                        liq_done.append(symbol)
                for symbol in liq_done:
                    self.pending_liquidations.remove(symbol)

            if self.pending_buys:
                completed = []
                for symbol, target_w in self.pending_buys.items():
                    if symbol in data.bars and self.securities[symbol].price > 0 and self.securities[symbol].is_tradable:
                        self.set_holdings(symbol, target_w)
                        completed.append(symbol)

                for symbol in completed:
                    del self.pending_buys[symbol]

            if (not self.pending_buys and not self.pending_liquidations) or self.stage2_days_elapsed >= 5:
                self.pending_buys.clear()
                self.pending_liquidations.clear()
                self.rebalance_stage = 0

    def on_end_of_algorithm(self):
        if self.portfolio.total_portfolio_value <= 0:
            return

        if self.spy_start_price and self.securities[self.spy].price > 0:
            idx_val = self.portfolio.total_portfolio_value
            spy_tr_val = 100000.0 * (self.securities[self.spy].price / self.spy_start_price)
            self.plot("Equity Curve (Line)", "Index Equity ($100k)", idx_val)
            self.plot("Equity Curve (Line)", "S&P 500 Total Return ($100k)", spy_tr_val)
            self.plot("Strategy Equity", "Index Line ($100k)", idx_val)
            self.plot("Strategy Equity", "S&P 500 Total Return ($100k)", spy_tr_val)

        invested = [
            (kvp.key.value, kvp.value.holdings_value / self.portfolio.total_portfolio_value, kvp.value.holdings_value)
            for kvp in self.portfolio if kvp.value.invested and kvp.key != self.spy
        ]
        invested.sort(key=lambda x: x[1], reverse=True)

        spy_end_price = self.securities[self.spy].price
        spy_tr_equity = 100000.0 * (spy_end_price / self.spy_start_price) if self.spy_start_price else 100000.0
        spy_tr_ret = ((spy_tr_equity / 100000.0) - 1.0) * 100
        idx_ret = ((self.portfolio.total_portfolio_value / 100000.0) - 1.0) * 100

        years = max(0.01, (self.time.date() - self.first_bar_date).days / 365.25) if self.first_bar_date else 1.0
        idx_cagr = ((self.portfolio.total_portfolio_value / 100000.0) ** (1.0 / years) - 1.0) * 100
        spy_tr_cagr = ((spy_tr_equity / 100000.0) ** (1.0 / years) - 1.0) * 100

        top50_weight = sum(x[1] for x in invested[:50]) * 100
        lines = [
            f"\n=== DATE AUDIT: {self.first_bar_date} -> {self.time.date()} ({years:.2f} yrs) ===",
            f"=== WEIGHTING ENGINE: {self.weight_distribution_mode} ===",
            f"=== FORMULA: log_size={self.use_log_size}, log_val={self.use_log_val}, roic^{self.exp_roic}, growth^{self.exp_growth}, vol^-{self.exp_vol} ===",
            f"=== INDEX TOTAL RETURN: {idx_ret:+.2f}% (CAGR: {idx_cagr:.2f}% | End: ${self.portfolio.total_portfolio_value:,.2f}) ===",
            f"=== S&P 500 TOTAL RETURN (DRIP): {spy_tr_ret:+.2f}% (CAGR: {spy_tr_cagr:.2f}% | End: ${spy_tr_equity:,.2f}) ===",
            f"=== TARGET INDEX SIZE: {self.target_index_size} | ACTUAL INVESTED: {len(invested)} | TOP 50 SHARE: {top50_weight:.1f}% ==="
        ]

        for rank, (ticker, weight, val) in enumerate(invested[:25], 1):
            lines.append(f"#{rank:03d}: {ticker:<6} | Weight: {weight*100:5.2f}% | Value: ${val:,.2f}")

        if len(invested) > 30:
            lines.append("... [Middle Holdings Omitted] ...")
            start_bottom = len(invested) - 4
            for rank, (ticker, weight, val) in enumerate(invested[-5:], start_bottom):
                lines.append(f"#{rank:03d}: {ticker:<6} | Weight: {weight*100:5.3f}% | Value: ${val:,.2f}")

        lines.append(f"=== TOTAL EQUITY: ${self.portfolio.total_portfolio_value:,.2f} ===")
        self.debug("\n".join(lines))
