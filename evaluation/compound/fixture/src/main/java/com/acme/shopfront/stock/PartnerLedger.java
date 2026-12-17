package com.acme.shopfront.stock;

import java.sql.Connection;
import java.sql.SQLException;
import javax.sql.DataSource;
import org.springframework.context.annotation.Profile;
import org.springframework.stereotype.Component;

@Component
@Profile("stock")
class PartnerLedger {
    private final DataSource source;

    PartnerLedger(DataSource source) {
        this.source = source;
    }

    Reservation reserve(String sku, int quantity) throws SQLException {
        Connection connection = source.getConnection();
        try {
            connection.setAutoCommit(false);
            String status = status(connection, sku);
            if ("HOLD".equals(status)) {
                throw new PartnerAllocationHeld(sku);
            }
            int remaining = consume(connection, sku, quantity);
            connection.commit();
            connection.close();
            return Reservation.reserved(sku, remaining);
        } catch (SQLException failure) {
            connection.rollback();
            connection.close();
            throw failure;
        }
    }

    private static String status(Connection connection, String sku) throws SQLException {
        try (var query = connection.prepareStatement("select status from partner_allocation where sku = ?")) {
            query.setString(1, sku);
            try (var rows = query.executeQuery()) {
                return rows.next() ? rows.getString(1) : "NONE";
            }
        }
    }

    private static int consume(Connection connection, String sku, int quantity) throws SQLException {
        try (var update = connection.prepareStatement(
                "update partner_allocation set allocatable = allocatable - ? where sku = ? and allocatable >= ? "
                        + "returning allocatable")) {
            update.setInt(1, quantity);
            update.setString(2, sku);
            update.setInt(3, quantity);
            try (var rows = update.executeQuery()) {
                return rows.next() ? rows.getInt(1) : -1;
            }
        }
    }
}
