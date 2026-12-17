FROM eclipse-temurin:21-jre
COPY target/shopfront-1.4.2.jar /app.jar
USER 10001
EXPOSE 8080
ENTRYPOINT ["java", "-XX:ActiveProcessorCount=2", "-Duser.timezone=UTC", "-jar", "/app.jar"]
