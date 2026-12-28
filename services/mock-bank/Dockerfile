FROM maven:3.9-eclipse-temurin-21 AS build
WORKDIR /src
COPY pom.xml .
RUN mvn -B -q dependency:go-offline
COPY src src
RUN mvn -B -q package

FROM eclipse-temurin:21-jre
COPY --from=build /src/target/mock-bank.jar /mock-bank.jar
USER 1000
EXPOSE 8080
ENTRYPOINT ["java", "-jar", "/mock-bank.jar"]
