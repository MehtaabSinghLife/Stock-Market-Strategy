- This can be run on the cloud via https://www.quantconnect.com or the LEAN engine.
- Quantconnect uses Morningstar's data for company fundamentals filed in mandatory SEC filings for publicly listed equities. The data is point-in-time, includes historical ticker symbols, and is free from restatement bias and lookahead bias.

Results from Fama French 5 regression: 
                 coef    std err          z      P>|z|      [0.025      0.975]
------------------------------------------------------------------------------
const          0.0067      0.002      4.164      0.000       0.004       0.010
Mkt-RF         1.0016      0.051     19.493      0.000       0.901       1.102
SMB            0.2094      0.102      2.056      0.040       0.010       0.409
HML           -0.1254      0.086     -1.457      0.145      -0.294       0.043
RMW            0.0852      0.113      0.755      0.450      -0.136       0.306
CMA           -0.1528      0.138     -1.110      0.267      -0.423       0.117

Dep. Variable:            Port_Excess   R-squared:                       0.688
Model:                            OLS   Adj. R-squared:                  0.684
Method:                 Least Squares   F-statistic:                     144.6
Date:                Fri, 25 Dec 2026   Prob (F-statistic):           1.07e-81
Time:                        19:45:29   Log-Likelihood:                 703.52
No. Observations:                 344   AIC:                            -1395.
Df Residuals:                     338   BIC:                            -1372.
Df Model:                           5                                         
Covariance Type:                  HAC                                         

- Assistance of an LLM was taken during writing of this code. The strategy however is personally designed.
