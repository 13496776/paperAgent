package com.paperagent.backend;

import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.scheduling.concurrent.ThreadPoolTaskScheduler;

/** Two isolated fixed-delay pollers; each schedules only its own recurring task. */
@Configuration
class EventSchedulers {
    @Bean("outboxScheduler") ThreadPoolTaskScheduler outboxScheduler() { return scheduler("outbox-"); }
    @Bean("consumerScheduler") ThreadPoolTaskScheduler consumerScheduler() { return scheduler("consumer-"); }
    @Bean("reconciliationScheduler") ThreadPoolTaskScheduler reconciliationScheduler() { return scheduler("reconcile-"); }

    private static ThreadPoolTaskScheduler scheduler(String name) {
        var scheduler = new ThreadPoolTaskScheduler();
        scheduler.setPoolSize(1);
        scheduler.setThreadNamePrefix(name);
        scheduler.setRemoveOnCancelPolicy(true);
        scheduler.setWaitForTasksToCompleteOnShutdown(true);
        scheduler.setAwaitTerminationSeconds(15);
        return scheduler;
    }
}
