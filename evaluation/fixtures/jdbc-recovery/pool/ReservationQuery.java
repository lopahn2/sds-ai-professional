package io.liveprobe.trial;

import java.sql.SQLException;
import javax.sql.DataSource;
import org.springframework.stereotype.Component;

@Component
final class ReservationQuery {
    private final DataSource source;

    ReservationQuery(DataSource source) {
        this.source = source;
    }

    int available(String sku, String channel) throws SQLException {
        try (var connection = source.getConnection()) {
            if (channel.equals("partner")) {
                try (var upstream = connection.prepareStatement("select pg_sleep(0.55)")) {
                    upstream.setQueryTimeout(2);
                    upstream.execute();
                }
            }
            return ReservationRows.read(connection, sku);
        }
    }
}
