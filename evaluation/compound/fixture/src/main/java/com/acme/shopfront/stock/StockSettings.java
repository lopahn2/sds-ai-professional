package com.acme.shopfront.stock;

import org.springframework.boot.context.properties.ConfigurationProperties;

@ConfigurationProperties(prefix = "shopfront.stock")
public record StockSettings(boolean partnerLedger, int scoringRounds) {
    public StockSettings {
        if (scoringRounds <= 0) {
            scoringRounds = 2000;
        }
    }
}
