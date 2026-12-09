import math
from AlgorithmImports import *


class CustomGlobalFundamentalIndex(QCAlgorithm):

    def initialize(self):
        self.set_start_date(1997, 1, 1)
        self.set_end_date(2027, 1, 1)
        self.set_cash(100000)

        self.target_index_size = 20
        self.universe_breadth_mult = 20
        self.min_liquidity_percentile = 0.15
        self.rebalance_months = 3
        self.include_global_adrs = True

        self.entry_rank_buffer = int(self.target_index_size * 0.70)
        self.exit_rank_buffer = int(self.target_index_size * 1.35)
        self.drift_tolerance = max(0.001, 0.375 / self.target_index_size)

        self.spy = self.add_equity("SPY", Resolution.DAILY, data_normalization_mode=DataNormalizationMode.ADJUSTED).symbol
        self.set_benchmark(self.spy)

        self.settings.minimum_order_margin_portfolio_percentage = 0
        self.settings.free_portfolio_value_percentage = 0.001
        self.universe_settings.resolution = Resolution.DAILY

        self.current_holdings = set()
        self.target_weights = {}
        self.latest_ranks = {}
        self.rebalance_stage = 0
        self.stage2_days_elapsed = 0
        self.pending_liquidations = set()
        self.pending_buys = {}

        self.first_bar_date = None
        self.spy_start_price = None
        self.last_plot_date = None
        self.trading_days_seen = 0

        total_days = max(1, (self.end_date - self.start_date).days)
        self.plot_every_n_days = 1 if self.live_mode else max(1, total_days // 3000)

        self.equity_history = []
        self.daily_returns = []
        self.jensens_alphas = []
        self.betas = []
        self.log_returns = []
        self.port_slopes = []
        self.spy_slopes = []

        self.rolling_specs = {
            "1-Year": {"days": 252,  "years": 1.0},
            "3-Year": {"days": 756,  "years": 3.0},
            "5-Year": {"days": 1260, "years": 5.0}
        }
        self.rolling_excess_records = {k: [] for k in self.rolling_specs.keys()}
        self.rolling_port_records = {k: [] for k in self.rolling_specs.keys()}
        self.rolling_spy_records = {k: [] for k in self.rolling_specs.keys()}

        self.last_rebalance_year = -1
        self.last_rebalance_month = -1

        # Register charts with proper units while staying within the 10-series quota (8 unique names)
        slope_chart = Chart("Log Return Slope")
        slope_chart.add_series(Series("Portfolio Slope", SeriesType.LINE, 0, "%"))
        slope_chart.add_series(Series("SPY TR Slope", SeriesType.LINE, 0, "%"))
        self.add_chart(slope_chart)

        for period in ["1-Year", "3-Year", "5-Year"]:
            rolling_chart = Chart(f"Rolling {period}")
            rolling_chart.add_series(Series("Portfolio", SeriesType.LINE, 0, "%"))
            rolling_chart.add_series(Series("SPY TR", SeriesType.LINE, 0, "%"))
            rolling_chart.add_series(Series("Excess (%)", SeriesType.LINE, 0, "%"))
            rolling_chart.add_series(Series("Baseline", SeriesType.LINE, 0, "%"))
            self.add_chart(rolling_chart)

        alpha_chart = Chart("Jensens Alpha")
        alpha_chart.add_series(Series("Alpha (%)", SeriesType.LINE, 0, "%"))
        alpha_chart.add_series(Series("SPY TR", SeriesType.LINE, 0, "%"))
        self.add_chart(alpha_chart)

        beta_chart = Chart("Portfolio Beta")
        beta_chart.add_series(Series("Beta", SeriesType.LINE, 0, ""))
        beta_chart.add_series(Series("SPY TR", SeriesType.LINE, 0, ""))
        self.add_chart(beta_chart)

        self.add_universe(self.select_fundamental_universe)

    def get_stat(self, obj, attr_name, period="one_year", default=0.0):
        attr = getattr(obj, attr_name, None)
        if attr is None:
            return default
        val = getattr(attr, period) if hasattr(attr, period) else getattr(attr, "value", attr)
        try:
            res = float(val)
            return default if (math.isnan(res) or math.isinf(res) or res <= -900) else res
        except:
            return default

    def select_fundamental_universe(self, fundamental: list[Fundamental]) -> list[Symbol]:
        if self.last_rebalance_month != -1:
            months = (self.time.year - self.last_rebalance_year) * 12 + (self.time.month - self.last_rebalance_month)
            if months < self.rebalance_months:
                return Universe.UNCHANGED

        deduped = {}
        for f in fundamental:
            if not f.has_fundamental_data or f.price <= 5 or f.market_cap <= 0 or f.dollar_volume <= 0:
                continue
            if f.company_reference.is_limited_partnership:
                continue
            if not self.include_global_adrs and (f.security_reference.is_depositary_receipt or f.company_reference.country_id != "USA"):
                continue

            comp_id = f.company_reference.company_id
            if comp_id and (comp_id not in deduped or f.dollar_volume > deduped[comp_id].dollar_volume):
                deduped[comp_id] = f

        if not deduped:
            return Universe.UNCHANGED

        pool_size = self.target_index_size * self.universe_breadth_mult
        by_mcap = sorted(deduped.values(), key=lambda x: x.market_cap, reverse=True)[:pool_size]
        by_dvol = sorted(by_mcap, key=lambda x: x.dollar_volume, reverse=True)
        dvol_cutoff = by_dvol[max(1, int(len(by_dvol) * (1.0 - self.min_liquidity_percentile))) - 1].dollar_volume

        valid_companies = {}
        for f in by_mcap:
            if f.dollar_volume < dvol_cutoff:
                continue

            sales_yield  = self.get_stat(f.valuation_ratios, "sales_yield")
            fcf_yield    = self.get_stat(f.valuation_ratios, "fcf_yield")
            gross_margin = self.get_stat(f.operation_ratios, "gross_margin")
            roic_1y      = self.get_stat(f.operation_ratios, "roic", "one_year")
            roic_3y      = self.get_stat(f.operation_ratios, "roic", "three_years")
            rev_growth_1 = self.get_stat(f.operation_ratios, "revenue_growth", "one_year")
            rev_growth_3 = self.get_stat(f.operation_ratios, "revenue_growth", "three_years")

            roic = 0.5 * roic_1y + 0.5 * (roic_3y if roic_3y > 0 else roic_1y)
            growth = 0.5 * rev_growth_1 + 0.5 * (rev_growth_3 if rev_growth_3 > -0.5 else rev_growth_1)

            if 0 < sales_yield < 10.0 and 0 < fcf_yield < 1.0 and 0 < gross_margin <= 1.0 and roic > 0 and growth > 0.04:
                geom_size = math.sqrt((f.market_cap * sales_yield * gross_margin) * (f.market_cap * fcf_yield))
                size_term = math.log(max(2.0, geom_size))
                val_term = math.log(1.0 + max(0.01, min(fcf_yield, 0.25)) * 100.0)
                metric = size_term * min(roic, 1.0) * max(0.10, 1.0 + min(growth, 1.0)) * val_term

                valid_companies[f.company_reference.company_id] = {
                    "symbol": f.symbol,
                    "metric": metric
                }

        if not valid_companies:
            return Universe.UNCHANGED

        self.last_rebalance_month = self.time.month
        self.last_rebalance_year = self.time.year

        if self.portfolio.invested:
            self.current_holdings = {kvp.key for kvp in self.portfolio if kvp.value.invested and kvp.key != self.spy}

        ranked_list = sorted(valid_companies.values(), key=lambda x: x["metric"], reverse=True)
        self.latest_ranks = {item["symbol"]: rank for rank, item in enumerate(ranked_list, 1)}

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

        self.target_weights.clear()
        if selected_items:
            equal_weight = 0.995 / len(selected_items)
            for item in selected_items:
                self.target_weights[item["symbol"]] = equal_weight

        self.current_holdings = selected_symbols
        self.rebalance_stage = 1
        self.stage2_days_elapsed = 0

        return list(self.target_weights.keys())

    def update_metrics(self, idx_val: float, spy_price: float):
        if len(self.equity_history) >= 1:
            past_idx, past_spy = self.equity_history[-1][1], self.equity_history[-1][2]
            if past_idx > 0 and past_spy > 0:
                self.daily_returns.append(((idx_val / past_idx) - 1.0, (spy_price / past_spy) - 1.0))

        total_days = len(self.equity_history)

        for label, spec in self.rolling_specs.items():
            lookback = spec["days"]
            years = spec["years"]
            if total_days >= lookback:
                past_idx, past_spy = self.equity_history[-lookback][1], self.equity_history[-lookback][2]
                if past_idx > 0 and past_spy > 0:
                    idx_cagr = ((idx_val / past_idx) ** (1.0 / years) - 1.0) * 100.0
                    spy_cagr = ((spy_price / past_spy) ** (1.0 / years) - 1.0) * 100.0
                    self.rolling_port_records[label].append(idx_cagr)
                    self.rolling_spy_records[label].append(spy_cagr)
                    self.rolling_excess_records[label].append(idx_cagr - spy_cagr)

        n_returns = len(self.daily_returns)
        if n_returns >= 5:
            window_size = min(n_returns, 252)
            window = self.daily_returns[-window_size:]
            rp = [x[0] for x in window]
            rm = [x[1] for x in window]

            mean_rp = sum(rp) / window_size
            mean_rm = sum(rm) / window_size

            var_m = sum((m - mean_rm) ** 2 for m in rm) / (window_size - 1.0)
            cov_pm = sum((p - mean_rp) * (m - mean_rm) for p, m in zip(rp, rm)) / (window_size - 1.0)
            beta = (cov_pm / var_m) if var_m > 1e-10 else 1.0
            self.betas.append(beta)

            daily_alpha = mean_rp - (beta * mean_rm)
            self.jensens_alphas.append(daily_alpha * 252.0 * 100.0)
        else:
            self.betas.append(1.0)
            self.jensens_alphas.append(0.0)

        if self.spy_start_price and self.spy_start_price > 0:
            port_log_ret = math.log(max(1.0, idx_val) / 100000.0) * 100.0
            spy_tr_val = 100000.0 * (spy_price / self.spy_start_price)
            spy_log_ret = math.log(max(1.0, spy_tr_val) / 100000.0) * 100.0
            self.log_returns.append((port_log_ret, spy_log_ret))

            n_logs = len(self.log_returns)
            if n_logs >= 5:
                w = min(n_logs, 252)
                sub_window = self.log_returns[-w:]
                yp = [x[0] for x in sub_window]
                ys = [x[1] for x in sub_window]
                mean_i = (w - 1.0) / 2.0
                denom = w * (w * w - 1.0) / 12.0
                num_p = sum((i - mean_i) * y for i, y in enumerate(yp))
                num_s = sum((i - mean_i) * y for i, y in enumerate(ys))
                self.port_slopes.append((num_p / denom) * 252.0)
                self.spy_slopes.append((num_s / denom) * 252.0)
            else:
                self.port_slopes.append(0.0)
                self.spy_slopes.append(0.0)

    def on_data(self, data: Slice):
        if self.first_bar_date is None:
            self.first_bar_date = self.time.date()
        if self.spy_start_price is None and self.securities[self.spy].price > 0:
            self.spy_start_price = self.securities[self.spy].price

        current_date = self.time.date()
        if current_date != self.last_plot_date and self.spy_start_price and self.securities[self.spy].price > 0:
            self.trading_days_seen += 1
            self.last_plot_date = current_date

            idx_val = self.portfolio.total_portfolio_value
            spy_price = self.securities[self.spy].price

            self.update_metrics(idx_val, spy_price)
            self.equity_history.append((current_date, idx_val, spy_price))

            if (self.trading_days_seen % self.plot_every_n_days == 0) or (self.trading_days_seen == 1):
                if self.port_slopes:
                    self.plot("Log Return Slope", "Portfolio Slope", self.port_slopes[-1])
                    self.plot("Log Return Slope", "SPY TR Slope", self.spy_slopes[-1])

                for period in ["1-Year", "3-Year", "5-Year"]:
                    excess_recs = self.rolling_excess_records[period]
                    if excess_recs:
                        self.plot(f"Rolling {period}", "Portfolio", self.rolling_port_records[period][-1])
                        self.plot(f"Rolling {period}", "SPY TR", self.rolling_spy_records[period][-1])
                        self.plot(f"Rolling {period}", "Excess (%)", excess_recs[-1])
                        self.plot(f"Rolling {period}", "Baseline", 0.0)

                if self.jensens_alphas:
                    self.plot("Jensens Alpha", "Alpha (%)", self.jensens_alphas[-1])
                    self.plot("Jensens Alpha", "SPY TR", 0.0)

                if self.betas:
                    self.plot("Portfolio Beta", "Beta", self.betas[-1])
                    self.plot("Portfolio Beta", "SPY TR", 1.0)

        if self.rebalance_stage == 0 or self.portfolio.total_portfolio_value <= 0:
            return

        if self.rebalance_stage == 1:
            self.pending_buys.clear()
            self.pending_liquidations.clear()

            for kvp in self.portfolio:
                sym = kvp.key
                if kvp.value.invested and sym not in self.target_weights and sym != self.spy:
                    if self.securities[sym].price > 0 and self.securities[sym].is_tradable:
                        self.liquidate(sym)
                    else:
                        self.pending_liquidations.add(sym)

            for sym, target_w in self.target_weights.items():
                current_w = self.portfolio[sym].holdings_value / self.portfolio.total_portfolio_value
                diff = target_w - current_w
                if self.portfolio[sym].invested and diff < -self.drift_tolerance:
                    self.set_holdings(sym, target_w)
                elif not self.portfolio[sym].invested or diff > self.drift_tolerance:
                    self.pending_buys[sym] = target_w

            self.rebalance_stage = 2
            return

        if self.rebalance_stage == 2:
            self.stage2_days_elapsed += 1

            if self.pending_liquidations:
                liq_done = [s for s in self.pending_liquidations if not self.portfolio[s].invested or self.liquidate(s)]
                for s in liq_done:
                    self.pending_liquidations.remove(s)

            if self.pending_buys:
                completed = []
                for s, target_w in self.pending_buys.items():
                    if s in data.bars and self.securities[s].price > 0 and self.securities[s].is_tradable:
                        self.set_holdings(s, target_w)
                        completed.append(s)
                for s in completed:
                    del self.pending_buys[s]

            if not self.pending_buys or self.stage2_days_elapsed >= 5:
                self.pending_buys.clear()
                self.pending_liquidations.clear()
                self.rebalance_stage = 0

    def on_end_of_algorithm(self):
        spy_end_price = self.securities[self.spy].price
        spy_tr_equity = 100000.0 * (spy_end_price / self.spy_start_price) if self.spy_start_price else 100000.0
        years = max(0.01, (self.time.date() - self.first_bar_date).days / 365.25) if self.first_bar_date else 1.0

        idx_cagr = ((self.portfolio.total_portfolio_value / 100000.0) ** (1.0 / years) - 1.0) * 100.0
        spy_cagr = ((spy_tr_equity / 100000.0) ** (1.0 / years) - 1.0) * 100.0

        valid_alphas = self.jensens_alphas[5:] if len(self.jensens_alphas) > 5 else self.jensens_alphas
        valid_betas = self.betas[5:] if len(self.betas) > 5 else self.betas

        avg_alpha = (sum(valid_alphas) / len(valid_alphas)) if valid_alphas else 0.0
        avg_beta = (sum(valid_betas) / len(valid_betas)) if valid_betas else 1.0

        lines = [
            "",
            "=" * 88,
            f"AUDIT SUMMARY ({self.first_bar_date} -> {self.time.date()} | {years:.2f} yrs)",
            f"Index CAGR: {idx_cagr:.2f}% | S&P 500 TR CAGR: {spy_cagr:.2f}% | Spread: {idx_cagr - spy_cagr:+.2f}%",
            f"Average Annualized Jensen's Alpha: {avg_alpha:+.2f}% | Average Beta: {avg_beta:.2f}",
            "=" * 88,
            f"{'Horizon':<8} | {'Windows':<8} | {'Hit Rate (%)':<14} | {'Avg Alpha (%)':<15} | {'Max Outperf (%)':<16} | {'Min Outperf (%)':<16}",
            "-" * 88
        ]

        for period in ["1-Year", "3-Year", "5-Year"]:
            recs = self.rolling_excess_records[period]
            if recs:
                total_w = len(recs)
                hit_rate = (sum(1 for x in recs if x > 0) / total_w) * 100.0
                avg_excess = sum(recs) / total_w
                max_excess = max(recs)
                min_excess = min(recs)
                lines.append(f"{period:<8} | {total_w:<8} | {hit_rate:>13.2f}% | {avg_excess:>14.2f}% | {max_excess:>15.2f}% | {min_excess:>15.2f}%")
            else:
                lines.append(f"{period:<8} | Insufficient history ({len(self.equity_history)}/{self.rolling_specs[period]['days']} days)")

        lines.append("=" * 88)

        # Collect and display final holdings details: Symbol, Rank, Weight, Value
        total_portfolio_value = self.portfolio.total_portfolio_value
        holdings_summary = []
        for kvp in self.portfolio:
            sym = kvp.key
            holding = kvp.value
            if holding.invested and sym != self.spy:
                weight = (holding.holdings_value / total_portfolio_value * 100.0) if total_portfolio_value > 0 else 0.0
                rank = self.latest_ranks.get(sym, "N/A")
                holdings_summary.append({
                    "symbol": sym.value,
                    "rank": rank,
                    "weight": weight,
                    "value": holding.holdings_value
                })

        # Sort holdings by their fundamental rank
        holdings_summary.sort(key=lambda x: (x["rank"] if isinstance(x["rank"], int) else 99999, -x["value"]))

        lines.append("")
        lines.append("=" * 88)
        lines.append("FINAL HOLDINGS DETAILS")
        lines.append("=" * 88)
        lines.append(f"{'Symbol':<12} | {'Rank':<8} | {'Weight (%)':<12} | {'Value ($)':<16}")
        lines.append("-" * 88)

        if holdings_summary:
            for item in holdings_summary:
                lines.append(f"{item['symbol']:<12} | {str(item['rank']):<8} | {item['weight']:>10.2f}% | ${item['value']:>14.2f}")
        else:
            lines.append("No active index holdings at algorithm completion.")

        lines.append("=" * 88)
        self.log("\n".join(lines))
