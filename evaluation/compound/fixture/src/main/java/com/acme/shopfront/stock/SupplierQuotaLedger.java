package com.acme.shopfront.stock;

import java.sql.Connection;
import java.sql.SQLException;
import javax.sql.DataSource;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Profile;
import org.springframework.stereotype.Component;

@Component
@Profile("stock")
class SupplierQuotaLedger {
    private final DataSource source;
    private final boolean enabled;

    SupplierQuotaLedger(DataSource source, @Value("${shopfront.stock.supplier.quota:false}") boolean enabled) {
        this.source = source;
        this.enabled = enabled;
    }

    boolean appliesTo(String channel) {
        return enabled && "wholesale".equals(channel);
    }

    void checkAllocation(String sku) throws SQLException, SupplierQuotaPending {
        Connection connection = source.getConnection();
        try {
            connection.setAutoCommit(false);
            try (var query = connection.prepareStatement("select allocation_state from supplier_quota where sku = ?")) {
                query.setString(1, sku);
                try (var rows = query.executeQuery()) {
                    if (rows.next() && "BACKORDER".equals(rows.getString(1))) {
                        throw new SupplierQuotaPending(sku);
                    }
                }
            }
            connection.commit();
        } catch (SQLException failure) {
            connection.rollback();
            connection.close();
            throw failure;
        }
        connection.close();
    }
}
